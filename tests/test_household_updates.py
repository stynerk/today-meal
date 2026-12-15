import asyncio
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import discord

from meal_alert.delivery import dispatch_pending
from meal_alert.discord_bot import HouseholdButton, MealBot
from meal_alert.domain import MealEvent, Pantry
from meal_alert.household_updates import classify
from meal_alert.replay import SAMPLE
from meal_alert.replay_household import HOUSEHOLD_SCENARIO, run_household_replay
from meal_alert.service import MealService
from meal_alert.state import Store

TODAY = date(2026, 12, 13)
LUNCH = MealEvent(
    scheduled_at=datetime.fromisoformat("2026-12-13T12:00:00+09:00"),
    meal="lunch",
    meal_date=TODAY,
)
RECURRING_LUNCH = MealEvent(
    scheduled_at=datetime.fromisoformat("2026-12-18T12:00:00+09:00"),
    meal="lunch",
    meal_date=date(2026, 12, 18),
)
PLANNED = "오늘 점심은 양배추국이라 패스해도 돼"
RECURRING = "양배추국은 매주 금요일 점심에 밖에서 먹는 거라 집엔 없어"
CANCEL = "매주 금요일 점심 반복 일정 해제해 주세요"
ADD = "지금은 타코 키트 있다"
REMOVE = "타코 키트를 재고에서 빼 주세요"


class HouseholdParserTests(unittest.TestCase):
    def test_exact_example_inputs_and_clear_commands(self):
        cases = (
            (PLANNED, "planned", "2026-12-13:lunch", False, ""),
            (RECURRING, "recurring", "4:lunch", False, "양배추국"),
            (CANCEL, "recurring", "4:lunch", True, ""),
            (ADD, "inventory", "타코키트", False, ""),
            (REMOVE, "inventory", "타코키트", True, ""),
            ("집에 국이 남았어요", "inventory", "국", False, ""),
            (
                "양배추국은 매주 금요일 점심에 모임에서 나오는 거라 집에는 그 국이 없어요",
                "recurring",
                "4:lunch",
                False,
                "양배추국",
            ),
            (
                "양배추국은 매주 금요일 점심에 모임에서 주시는 거여서 집에 없어요",
                "recurring",
                "4:lunch",
                False,
                "양배추국",
            ),
            ("토요일 저녁엔 매번 외식이야", "recurring", "5:dinner", False, ""),
        )
        for text, kind, key, remove, away_dish in cases:
            with self.subTest(text=text):
                change = classify(text, TODAY)
                assert change is not None
                self.assertEqual(
                    (change.kind, change.key, change.remove, change.away_dish),
                    (kind, key, remove, away_dish),
                )

    def test_ambiguous_or_external_statements_never_become_updates(self):
        for text in (
            "밖에서 먹고 국이 남았어요",
            "식당에 타코 키트가 있어",
            "오늘 저녁 외식 안 해요",
            "매주 금요일 점심에 밖에서 안 먹어요",
            "양배추국은 매주 금요일 점심에 모임에서 안 주는 거라 집엔 없어",
            "양배추국은 매주 금요일 점심에 모임에서 주는 거라 집엔 없을 때도 있어",
            "양배추국은 매주 금요일 점심에 모임에서 주는 거라 집엔 없지 않아",
            "양배추국은 매주 금요일 점심에 모임에서 주는 거라 집엔 칼이 없어",
            "키트가 있어요?",
            "타코 키트랑 떡이 있어",
            "이번 주 일요일 반복 일정 취소해 주세요",
            "브로콜리는 따로 담아 주세요.",
        ):
            with self.subTest(text=text):
                self.assertIsNone(classify(text, TODAY))


class HouseholdUpdateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "replay.sqlite3"
        self.store = Store(self.path)
        self.model = Mock(side_effect=AssertionError("unexpected model call"))
        self.service = MealService(self.store, SAMPLE, self.model, mode="replay")
        self.sent: list[dict[str, Any]] = []

    async def send(self, message: dict[str, Any], content: str) -> int:
        self.assertEqual(message["kind"], "household")
        self.assertEqual(content, message["payload"]["label"])
        self.sent.append(message)
        return 1000 + message["id"]

    async def request(
        self, source_id: int, message: str, *, reference_id: int | None = None
    ) -> tuple[int, int]:
        self.assertTrue(
            self.service.handle_text(
                source_id, message, today=TODAY, reference_id=reference_id
            )
        )
        await dispatch_pending(self.store, self.send)
        request = self.sent[-1]["id"]
        return request, 1000 + request

    async def test_confirmed_plan_skips_without_read_model_or_send(self):
        request, message = await self.request(1, PLANNED, reference_id=876)
        self.assertIsNone(self.store.household_updates().hold_reason(LUNCH))
        self.assertFalse(
            self.store.answer_household_change(request, message + 10, True)
        )
        self.assertTrue(self.store.answer_household_change(request, message, True))
        with patch.object(
            self.service, "household", side_effect=AssertionError
        ) as read:
            self.assertFalse(self.service.scheduled(LUNCH))
            read.assert_not_called()
        self.model.assert_not_called()
        await dispatch_pending(self.store, self.send)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(
            [
                row["action"]
                for row in self.store.audit()
                if row["event_key"] == LUNCH.key
            ],
            ["event_received", "held"],
        )
        self.assertEqual(
            Store(self.path).household_updates().hold_reason(LUNCH),
            (
                "confirmed_planned_meal",
                "양배추국이라 패스해도 돼",
            ),
        )

    async def test_recurrence_remains_until_cancellation_is_confirmed(self):
        self.assertTrue(
            self.store.answer_household_change(
                *(await self.request(1, RECURRING)), True
            )
        )
        before = self.store.household_updates().hold_reason(RECURRING_LUNCH)
        self.assertIsNotNone(before)
        remove = await self.request(2, CANCEL)
        self.assertEqual(
            self.store.household_updates().hold_reason(RECURRING_LUNCH), before
        )
        self.assertTrue(self.store.answer_household_change(*remove, False))
        self.assertEqual(
            self.store.household_updates().hold_reason(RECURRING_LUNCH), before
        )
        self.assertTrue(
            self.store.answer_household_change(*(await self.request(3, CANCEL)), True)
        )
        self.assertIsNone(
            Store(self.path).household_updates().hold_reason(RECURRING_LUNCH)
        )

    async def test_saved_weekday_schedule_and_planned_meal_hold_new_slots(self):
        requests = (
            (1, "매주 월요일 저녁에 외식해요"),
            (2, "내일 아침은 토스트로 정했어요"),
        )
        for message_id, text in requests:
            self.assertTrue(
                self.store.answer_household_change(
                    *(await self.request(message_id, text)), True
                )
            )
        self.service.store = Store(self.path)
        for when, reason in (
            ("2026-12-13T22:00:00+09:00", "confirmed_planned_meal"),
            ("2026-12-14T17:30:00+09:00", "confirmed_recurring_meal"),
            ("2026-12-21T17:30:00+09:00", "confirmed_recurring_meal"),
        ):
            with self.subTest(when=when):
                event = MealEvent.matching(datetime.fromisoformat(when))
                assert event is not None
                with patch.object(self.service, "household") as read:
                    self.assertFalse(self.service.scheduled(event))
                    read.assert_not_called()
                self.assertEqual(
                    self.service.store.audit()[-1]["details"]["source"], reason
                )
        self.model.assert_not_called()
        self.assertIsNone(self.service.store.take_delivery())

    async def test_inventory_remove_requires_approval_and_duplicate_is_audited(self):
        pantry = Pantry(
            confirmed=["감자"], freezer=["타코 키트"], uncertain=["양배추국"]
        )
        add = await self.request(1, ADD)
        self.assertEqual(self.store.household_updates().pantry(pantry), pantry)
        self.assertTrue(self.store.answer_household_change(*add, True))
        confirmed = self.store.household_updates().pantry(pantry)
        self.assertEqual(confirmed.confirmed, ["감자", "타코 키트"])
        self.assertEqual(confirmed.freezer, [])
        self.assertFalse(self.service.handle_text(1, ADD, today=TODAY))
        remove = await self.request(2, REMOVE)
        self.assertTrue(self.store.answer_household_change(*remove, False))
        self.assertEqual(self.store.household_updates().pantry(pantry), confirmed)
        remove = await self.request(3, REMOVE)
        replies = await asyncio.gather(
            *(
                asyncio.to_thread(self.store.answer_household_change, *remove, True)
                for _ in range(2)
            )
        )
        self.assertEqual(sorted(replies), [False, True])
        self.assertEqual(
            Store(self.path).household_updates().pantry(pantry),
            Pantry(confirmed=["감자"], uncertain=["양배추국"]),
        )
        actions = [row["action"] for row in self.store.audit()]
        self.assertEqual(actions.count("household_answer_duplicate"), 1)
        self.assertEqual(actions.count("household_input_duplicate"), 1)

    async def test_explicit_absence_overrides_stale_pantry_until_reconfirmed(self):
        pantry = Pantry(confirmed=["양배추국"])
        self.assertTrue(
            self.store.answer_household_change(
                *(await self.request(1, RECURRING)), True
            )
        )
        updates = self.store.household_updates()
        self.assertEqual(updates.pantry(pantry).confirmed, [])
        self.assertEqual(
            updates.unavailable_away_dishes(updates.pantry(pantry)), ["양배추국"]
        )
        self.assertTrue(
            self.store.answer_household_change(
                *(await self.request(2, "집에 양배추국이 남았어요")), True
            )
        )
        updated = Store(self.path).household_updates()
        self.assertEqual(updated.pantry(pantry).confirmed, ["양배추국"])
        self.assertEqual(updated.unavailable_away_dishes(updated.pantry(pantry)), [])

    async def test_existing_sqlite_gains_household_storage(self):
        self.store.log("legacy", "held", reason="기존 기록")
        with self.store.transaction(write=True) as db:
            db.execute("DROP TABLE household_requests")
        self.store = Store(self.path)
        self.service.store = self.store
        self.assertEqual(self.store.audit()[0]["event_key"], "legacy")
        self.assertTrue(
            self.store.answer_household_change(*(await self.request(1, ADD)), True)
        )

    async def test_discord_scope_and_persistent_buttons(self):
        bot = MealBot(self.service, channel_id=99, owner_id=88)
        self.addAsyncCleanup(bot.close)
        channel = SimpleNamespace(id=99, send=AsyncMock())
        content = {
            "id": 1,
            "author": SimpleNamespace(id=88, bot=False),
            "channel": channel,
            "reference": None,
            "content": ADD,
            "type": discord.MessageType.default,
        }
        with patch.object(bot, "private_channel", return_value=channel):
            await bot.on_message(
                cast(
                    discord.Message,
                    SimpleNamespace(
                        **(content | {"author": SimpleNamespace(id=87, bot=False)})
                    ),
                )
            )
            channel.send.assert_not_called()
            channel.send.return_value = SimpleNamespace(id=2001)
            await bot.on_message(cast(discord.Message, SimpleNamespace(**content)))
            view = channel.send.call_args.kwargs["view"]
            self.assertEqual(
                [item.item.label for item in view.children], ["맞아요", "아니에요"]
            )
            button = view.children[0]
            self.assertIsInstance(button, HouseholdButton)
            interaction = SimpleNamespace(
                client=bot,
                user=SimpleNamespace(id=87),
                channel_id=99,
                message=SimpleNamespace(id=2001),
                response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            await button.callback(interaction)
            interaction.response.defer.assert_not_called()
            self.assertEqual(self.store.household_updates().inventory, {})
            interaction.user.id = 88
            interaction.message.id = 1001
            await button.callback(interaction)
            self.assertEqual(self.store.household_updates().inventory, {})
            interaction.message.id = 2001
            await button.callback(interaction)
            self.assertIn("타코키트", self.store.household_updates().inventory)

    async def test_review_examples_reach_discord_confirmation_and_apply_only_after_it(
        self,
    ):
        bot = MealBot(self.service, channel_id=99, owner_id=88)
        self.addAsyncCleanup(bot.close)
        channel = SimpleNamespace(id=99, send=AsyncMock())
        examples = (
            (
                "양배추국은 매주 금요일 점심에 지역 행사에서 주는 거라 집엔 없어",
                ("매주 금요일 점심", "건너뛰고", "‘양배추국’ 재고가 집에 없다고"),
                "recurring",
                "4:lunch",
            ),
            (
                "양배추국은 매주 금요일 점심에 ~ 주는 거라 집엔 없어",
                ("매주 금요일 점심", "‘양배추국’ 재고가 집에 없다고"),
                "recurring",
                "4:lunch",
            ),
            (PLANNED, ("점심 알림", "건너뛸까요"), "planned", None),
            (ADD, ("‘타코 키트’ 재고를 추가할까요",), "inventory", "타코키트"),
            (
                "금요일 점심은 매주 밖에서 먹어",
                ("매주 금요일 점심", "건너뛸까요"),
                "recurring",
                "4:lunch",
            ),
            (
                "토요일 저녁은 매번 외식이야",
                ("매주 토요일 저녁", "건너뛸까요"),
                "recurring",
                "5:dinner",
            ),
        )
        with patch.object(bot, "private_channel", return_value=channel):
            for index, (body, parts, kind, expected_key) in enumerate(
                examples, start=1
            ):
                with self.subTest(body=body):
                    channel.send.return_value = SimpleNamespace(id=1000 + index)
                    message = SimpleNamespace(
                        id=index,
                        author=SimpleNamespace(id=88, bot=False),
                        channel=channel,
                        reference=None,
                        content=body,
                        type=discord.MessageType.default,
                    )
                    await bot.on_message(cast(discord.Message, message))
                    self.assertEqual(channel.send.call_count, index)
                    args, kwargs = channel.send.call_args
                    for part in parts:
                        self.assertIn(part, args[0])
                    self.assertEqual(
                        [item.item.label for item in kwargs["view"].children],
                        ["맞아요", "아니에요"],
                    )
                    proposed = next(
                        row["details"]
                        for row in reversed(self.store.audit())
                        if row["action"] == "household_change_proposed"
                    )
                    self.assertEqual(proposed["change"]["kind"], kind)
                    if expected_key is not None:
                        self.assertEqual(proposed["change"]["key"], expected_key)
                    if index == 1:
                        self.assertEqual(self.store.household_updates().inventory, {})
                        self.assertIsNone(
                            self.store.household_updates().hold_reason(RECURRING_LUNCH)
                        )
                        self.assertTrue(
                            self.store.answer_household_change(
                                proposed["request_id"], 1000 + index, True
                            )
                        )
                        updates = self.store.household_updates()
                        self.assertEqual(
                            updates.pantry(Pantry(confirmed=["양배추국"])).confirmed, []
                        )
                        self.assertEqual(
                            updates.hold_reason(RECURRING_LUNCH),
                            (
                                "confirmed_recurring_meal",
                                "지역 행사에서 주는 거라 집엔 없어",
                            ),
                        )

    async def test_unknown_asks_once_and_understood_followup_gets_confirmation(self):
        bot = MealBot(self.service, channel_id=99, owner_id=88)
        self.addAsyncCleanup(bot.close)
        channel = SimpleNamespace(id=99, send=AsyncMock())
        author = SimpleNamespace(id=88, bot=False)
        first = {
            "id": 1,
            "author": author,
            "channel": channel,
            "reference": None,
            "content": "지난번 거 그대로 할까",
            "type": discord.MessageType.default,
        }
        followup = first | {
            "id": 2,
            "reference": SimpleNamespace(channel_id=99, message_id=1001),
            "type": discord.MessageType.reply,
            "content": "그때랑 비슷하게요",
        }

        async def receive(data):
            await bot.on_message(cast(discord.Message, SimpleNamespace(**data)))

        with patch.object(bot, "private_channel", return_value=channel):
            await receive(first | {"author": SimpleNamespace(id=87, bot=False)})
            await receive(first | {"channel": SimpleNamespace(id=98)})
            channel.send.assert_not_called()
            channel.send.return_value = SimpleNamespace(id=1001)
            await receive(first)
            args, kwargs = channel.send.call_args
            self.assertIn("일정이나 재고로 기억할까요?", args[0])
            self.assertIn("유부초밥 키트 있어요", args[0])
            self.assertNotIn("view", kwargs)
            request_id = self.store.audit()[0]["details"]["request_id"]
            self.assertFalse(self.store.answer_household_change(request_id, 1001, True))
            self.service.store = Store(self.path)
            await receive(first)
            await receive(followup)
            channel.send.assert_called_once()
            channel.send.return_value = SimpleNamespace(id=1002)
            await receive(followup | {"id": 3, "content": ADD})
            self.assertEqual(channel.send.call_count, 2)
            self.assertIn("view", channel.send.call_args.kwargs)
        self.assertEqual(self.store.household_updates().inventory, {})
        entries = [
            row
            for row in self.store.audit()
            if row["action"] == "household_clarification_requested"
        ]
        self.assertEqual(
            [row["details"]["input"] for row in entries], [first["content"]]
        )
        self.model.assert_not_called()

    async def test_pending_clarification_delivers_after_store_restart(self):
        self.assertTrue(self.service.handle_text(1, "지난번 거 그대로요"))
        reopened = Store(self.path)
        sent = AsyncMock(return_value=1001)
        await dispatch_pending(reopened, sent)
        await dispatch_pending(reopened, sent)
        sent.assert_awaited_once()
        delivery, question = sent.call_args.args
        self.assertEqual(delivery["kind"], "clarification")
        self.assertIn("일정이나 재고로 기억할까요?", question)

    async def test_fictional_replay_excludes_outside_soup_and_uses_confirmed_kit(self):
        when = datetime.fromisoformat("2026-12-14T17:30:00+09:00")
        event = MealEvent.matching(when)
        assert event is not None
        output = []
        self.assertEqual(
            await run_household_replay(
                event,
                HOUSEHOLD_SCENARIO,
                self.store,
                household=SAMPLE,
                emit=output.append,
            ),
            0,
        )
        rows = self.store.audit()
        pantry = next(
            row["details"]["result"]["inventory"]
            for row in rows
            if row["event_key"] == event.key
            and row["details"].get("tool") == "read_household"
        )
        self.assertIn("유부초밥 키트", pantry["confirmed"])
        self.assertNotIn("버섯국", pantry["confirmed"])
        self.assertEqual(self.store.shopping(), [])
