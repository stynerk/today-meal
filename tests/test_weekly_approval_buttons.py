import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock, patch

import discord

from meal_alert.discord_bot import MealBot, WeeklyButton, WeeklyEditModal
from meal_alert.domain import KST
from meal_alert.service import MealService
from meal_alert.state import Store
from meal_alert.weekly_approval import Approval, WeeklyTarget, parse_approval
from meal_alert.weekly_plan import replay_weekly_model

NOW = datetime(2026, 12, 17, 19, 30, tzinfo=KST)
START = NOW.date()


class WeeklyApprovalButtonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "weekly.sqlite3"
        self.household = self.path.with_name("household.json")
        self.household.write_text('{"preferences":[]}', encoding="utf-8")
        self.service = self.open_service()

    def open_service(self) -> MealService:
        return MealService(
            Store(self.path),
            self.household,
            lambda event, _: replay_weekly_model(event.meal_date),
            mode="live",
            weekly_mode=True,
        )

    def draft(self) -> int:
        return self.service.create_weekly_draft(START, {}, today=START)[0]

    def test_original_approval_phrases_and_negative_sentences(self):
        for phrase in (
            "승인",
            "ㅇㅋ 승인",
            "계획 승인",
            "승인 3",
            "3 승인",
            "주간계획승인3",
            "주간 계획 승인 3번",
            "네! 승인 3번. 좋아요!",
            "아! 승인 3",
        ):
            with self.subTest(phrase):
                approval = parse_approval(phrase)
                assert approval is not None
                self.assertIn(approval.kind, (None, "plan"))
        for phrase in ("장보기 승인", "장보기 ok", "장보기도 승인"):
            self.assertEqual(parse_approval(phrase), Approval("shopping", None))
        for phrase in ("둘 다 승인", "계획이랑 장보기 승인"):
            self.assertEqual(parse_approval(phrase), Approval("both", None))
        for phrase in (
            "승인 전에 화요일 바꿔줘",
            "승인하지 마",
            "3 승인 4",
            "승인 3?",
            "ㅇㅋ",
        ):
            self.assertIsNone(parse_approval(phrase))
        self.assertEqual(parse_approval("ㅇㅋ", replying=True), Approval(None, None))

    def test_ambiguity_reply_and_duplicate_plan(self):
        ident = self.draft()
        other = self.service.create_weekly_draft(
            START + timedelta(days=7), {}, today=START
        )[0]
        ambiguous = self.service.weekly_text(1, "승인", NOW) or ""
        self.assertIn(f"{ident}번", ambiguous)
        self.assertIn(f"{other}번", ambiguous)
        self.assertIsNone(self.service.weekly_text(2, "ㅇㅋ", NOW, reference_id=999))
        self.service.weekly.record_notice_message(40, WeeklyTarget(ident, "plan"))
        self.assertIn(
            "대상이 달라",
            self.service.weekly_text(3, f"승인 {other}", NOW, reference_id=40) or "",
        )
        resumed = self.open_service()
        self.assertIn(
            "오늘 22:00", resumed.weekly_text(4, "ㅇㅋ", NOW, reference_id=40) or ""
        )
        self.assertIn(
            "이미 처리", resumed.weekly_text(5, "승인", NOW, reference_id=40) or ""
        )
        self.assertIsNone(resumed.weekly_text(6, "승인 전에 화요일 바꿔줘", NOW))
        self.assertEqual(
            sum(x["action"] == "weekly_plan_approved" for x in resumed.store.audit()), 1
        )

    def test_both_reported_messages_approve_draft_three(self):
        for phrase in ("승인 3", "주간계획 승인 3"):
            with (
                self.subTest(phrase=phrase),
                tempfile.TemporaryDirectory() as directory,
            ):
                service = MealService(
                    Store(Path(directory) / "weekly.sqlite3"),
                    self.household,
                    lambda event, _: replay_weekly_model(event.meal_date),
                    mode="live",
                    weekly_mode=True,
                )
                for menu in ("샌드위치", "오트밀", "토스트"):
                    ident, planned = service.create_weekly_draft(
                        START, {f"{START}:breakfast": menu}, today=START
                    )
                self.assertEqual(ident, 3)
                self.assertIn(
                    "주간 식단을 승인했어요", service.weekly_text(1, phrase, NOW) or ""
                )
                self.assertEqual(service.weekly.plan_for(START), planned)

    def test_both_approvals_and_zero_does_not_select_current_plan(self):
        ident = self.draft()
        self.assertIn("찾지 못했어요", self.service.weekly_text(1, "승인 0", NOW) or "")
        self.assertTrue(
            self.service.weekly.target_available(WeeklyTarget(ident, "plan"))
        )
        self.assertIn(
            "장보기 목록에 담았어요",
            self.service.weekly_text(2, "둘 다 승인", NOW) or "",
        )
        self.assertFalse(
            self.service.weekly.target_available(WeeklyTarget(ident, "shopping"))
        )
        self.assertTrue(self.service.store.shopping())
        for action in ("weekly_plan_approved", "weekly_shopping_approved"):
            self.assertEqual(
                sum(x["action"] == action for x in self.service.store.audit()), 1
            )

    def test_legacy_format_resend_gets_one_new_button_notice(self):
        ident = self.draft()
        with self.service.store.transaction(write=True) as db:
            db.execute(
                "INSERT INTO weekly_notices(name, content, state) VALUES (?, 'older', 'sent')",
                (f"format-resend:{ident}",),
            )
        self.assertEqual(
            self.service.weekly.queue_format_resend(START, ident), (ident, True)
        )
        self.assertEqual(
            self.service.weekly.queue_format_resend(START, ident), (ident, False)
        )
        notice = self.service.weekly.take_notice()
        assert notice is not None
        self.assertEqual(
            self.service.weekly.notice_target(notice[0]), WeeklyTarget(ident, "plan")
        )

    async def test_real_discord_path_has_owner_only_persistent_button_and_stale_feedback(
        self,
    ):
        ident = self.draft()
        bot = MealBot(self.service, channel_id=40, owner_id=41)
        self.addAsyncCleanup(bot.close)
        channel = SimpleNamespace(send=AsyncMock())
        channel.send.side_effect = [SimpleNamespace(id=100 + i) for i in range(12)]
        await bot.send_weekly_notices(cast(discord.TextChannel, channel))
        content = channel.send.await_args_list[-1]
        view = content.kwargs["view"]
        self.assertTrue(view.is_persistent())
        self.assertEqual(
            [child.item.label for child in view.children], ["승인", "수정"]
        )
        message_id = 100 + channel.send.await_count - 1
        self.assertEqual(
            self.service.weekly.notice_message_target(message_id),
            WeeklyTarget(ident, "plan"),
        )
        message = SimpleNamespace(id=message_id, edit=AsyncMock())
        action = view.children[0]
        self.assertIsInstance(action, WeeklyButton)

        def interaction(owner: int) -> SimpleNamespace:
            return SimpleNamespace(
                client=bot,
                user=SimpleNamespace(id=owner),
                channel_id=40,
                message=message,
                response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
                is_expired=Mock(return_value=False),
            )

        wrong = interaction(99)
        await action.callback(cast(discord.Interaction, wrong))
        wrong.response.send_message.assert_awaited_once()
        self.assertTrue(
            self.service.weekly.target_available(WeeklyTarget(ident, "plan"))
        )
        bot.meals = self.open_service()
        assert action.item.custom_id
        match = WeeklyButton.__discord_ui_compiled_template__.fullmatch(
            action.item.custom_id
        )
        assert match
        owner = interaction(41)
        recovered = await WeeklyButton.from_custom_id(
            cast(discord.Interaction, owner), action.item, match
        )
        with (
            patch.object(bot, "private_channel", return_value=channel),
            patch("meal_alert.discord_bot.datetime") as clock,
        ):
            clock.now.return_value = NOW
            await recovered.callback(cast(discord.Interaction, owner))
            await recovered.callback(cast(discord.Interaction, owner))
        self.assertFalse(
            self.service.weekly.target_available(WeeklyTarget(ident, "plan"))
        )
        self.assertTrue(
            all(
                child.item.disabled
                for child in message.edit.await_args.kwargs["view"].children
            )
        )
        self.assertIn("이미 처리", owner.followup.send.await_args.args[0])
        self.assertIsInstance(channel.send.await_args.kwargs["view"], discord.ui.View)

    def test_ended_week_is_not_approved_even_with_explicit_number(self):
        ident = self.draft()
        later = NOW + timedelta(days=7)
        answer = self.service.weekly_text(10, f"승인 {ident}", later) or ""
        self.assertIn("끝난", answer)
        self.assertFalse(
            self.service.weekly.target_available(
                WeeklyTarget(ident, "plan"), later.date()
            )
        )

    async def test_edit_button_opens_owner_modal_and_submits_partial_changes(self):
        ident = self.draft()
        target = WeeklyTarget(ident, "plan")
        self.service.weekly.record_notice_message(999, target)
        resumed = self.open_service()
        bot = MealBot(resumed, channel_id=40, owner_id=41)
        self.addAsyncCleanup(bot.close)
        channel = SimpleNamespace(
            send=AsyncMock(side_effect=[SimpleNamespace(id=200 + i) for i in range(20)])
        )
        source = SimpleNamespace(id=999, edit=AsyncMock())

        def interaction(owner: int) -> SimpleNamespace:
            return SimpleNamespace(
                id=901,
                client=bot,
                user=SimpleNamespace(id=owner),
                channel_id=40,
                message=source,
                response=SimpleNamespace(
                    send_message=AsyncMock(), send_modal=AsyncMock(), defer=AsyncMock()
                ),
                followup=SimpleNamespace(send=AsyncMock()),
            )

        edit = WeeklyButton(target, False)
        wrong = interaction(99)
        allowed = interaction(41)
        with (
            patch.object(bot, "private_channel", return_value=channel),
            patch("meal_alert.discord_bot.datetime") as clock,
        ):
            clock.now.return_value = NOW
            await edit.callback(cast(discord.Interaction, wrong))
            wrong.response.send_modal.assert_not_called()
            await edit.callback(cast(discord.Interaction, allowed))
            modal = allowed.response.send_modal.await_args.args[0]
            self.assertIsInstance(modal, WeeklyEditModal)
            with patch.object(
                type(modal.change),
                "value",
                "가상불명, 목요일 저녁 카레, 금요일 아침 빵",
            ):
                await modal.on_submit(cast(discord.Interaction, wrong))
                wrong.response.send_message.assert_awaited()
                await modal.on_submit(cast(discord.Interaction, allowed))
        status = allowed.followup.send.await_args.args[0]
        self.assertIn("가상불명", status)
        self.assertNotIn("목요일 저녁 카레", status)
        pending = resumed.weekly.pending(START)
        assert pending is not None
        next_id, plan = pending
        self.assertNotEqual(ident, next_id)
        dinner = plan.meal_for(START, "dinner")
        breakfast = plan.meal_for(START + timedelta(days=1), "breakfast")
        assert dinner and breakfast
        self.assertEqual(dinner.fixed_menu, "카레")
        self.assertEqual(breakfast.fixed_menu, "빵")
        self.assertIsNotNone(channel.send.await_args)
        previews = [call.args[0] for call in channel.send.await_args_list]
        self.assertTrue(previews[0].startswith("변경: 12-17(목) [저녁]"))
        self.assertIn("→ 카레", previews[0])
        view = channel.send.await_args.kwargs["view"]
        self.assertEqual(view.children[0].target, WeeklyTarget(next_id, "plan"))

    def test_shopping_modal_changes_new_candidates_and_keeps_original_plan(self):
        ident = self.draft()
        self.assertTrue(self.service.weekly.approve_plan(ident, today=START))
        target = WeeklyTarget(ident, "shopping")
        original = self.service.weekly.plan_for(START)
        info = self.service.weekly_edit(801, "빼기: 우유, 추가: 돼지고기", NOW, target)
        self.assertIn("새 초안", info)
        pending = self.service.weekly.pending(START)
        assert pending is not None
        next_id, plan = pending
        self.assertEqual(original, plan)
        self.assertFalse(self.service.weekly.approve_shopping(ident, today=START))
        self.assertFalse(self.service.store.shopping())
        self.assertIn("돼지고기", self.service.weekly.format_draft(next_id))
        self.assertTrue(self.service.weekly.approve_plan(next_id, today=START))
        self.assertTrue(self.service.weekly.approve_shopping(next_id, today=START))
        self.assertIn("우유", self.service.weekly.approved_inventory(START))

    def test_all_unrecognized_edit_does_not_create_a_draft(self):
        ident = self.draft()
        response = self.service.weekly_edit(
            801, "알 수 없는 문장", NOW, WeeklyTarget(ident, "plan")
        )
        self.assertIn("알 수 없는 문장", response)
        pending = self.service.weekly.pending(START)
        assert pending is not None
        self.assertEqual(pending[0], ident)
