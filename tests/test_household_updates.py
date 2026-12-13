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
PLANNED = "오늘 점심은 미역국이라 패스해도 돼"
RECURRING = "미역국은 매주 일요일 점심에 밖에서 먹는 거라 집엔 없어"
CANCEL = "매주 일요일 점심 반복 일정 해제해 주세요"
ADD = "지금은 유부초밥 키트 있다"
REMOVE = "유부초밥 키트를 재고에서 빼 주세요"


class HouseholdParserTests(unittest.TestCase):
    def test_exact_example_inputs_and_clear_commands(self):
        cases = (
            (PLANNED, "planned", "2026-12-13:lunch", False, ""),
            (RECURRING, "recurring", "6:lunch", False, "미역국"),
            (CANCEL, "recurring", "6:lunch", True, ""),
            (ADD, "inventory", "유부초밥키트", False, ""),
            (REMOVE, "inventory", "유부초밥키트", True, ""),
            ("집에 국이 남았어요", "inventory", "국", False, ""),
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
            "식당에 유부초밥 키트가 있어",
            "오늘 저녁 외식 안 해요",
            "매주 일요일 점심에 밖에서 안 먹어요",
            "키트가 있어요?",
            "유부초밥 키트랑 떡이 있어",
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
                "미역국이라 패스해도 돼",
            ),
        )

    async def test_recurrence_remains_until_cancellation_is_confirmed(self):
        self.assertTrue(
            self.store.answer_household_change(
                *(await self.request(1, RECURRING)), True
            )
        )
        before = self.store.household_updates().hold_reason(LUNCH)
        self.assertIsNotNone(before)
        remove = await self.request(2, CANCEL)
        self.assertEqual(self.store.household_updates().hold_reason(LUNCH), before)
        self.assertTrue(self.store.answer_household_change(*remove, False))
        self.assertEqual(self.store.household_updates().hold_reason(LUNCH), before)
        self.assertTrue(
            self.store.answer_household_change(*(await self.request(3, CANCEL)), True)
        )
        self.assertIsNone(Store(self.path).household_updates().hold_reason(LUNCH))

    async def test_inventory_remove_requires_approval_and_duplicate_is_audited(self):
        pantry = Pantry(
            confirmed=["감자"], freezer=["유부초밥 키트"], uncertain=["미역국"]
        )
        add = await self.request(1, ADD)
        self.assertEqual(self.store.household_updates().pantry(pantry), pantry)
        self.assertTrue(self.store.answer_household_change(*add, True))
        confirmed = self.store.household_updates().pantry(pantry)
        self.assertEqual(confirmed.confirmed, ["감자", "유부초밥 키트"])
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
            Pantry(confirmed=["감자"], uncertain=["미역국"]),
        )
        actions = [row["action"] for row in self.store.audit()]
        self.assertEqual(actions.count("household_answer_duplicate"), 1)
        self.assertEqual(actions.count("household_input_duplicate"), 1)

    async def test_explicit_absence_overrides_stale_pantry_until_reconfirmed(self):
        pantry = Pantry(confirmed=["미역국"])
        self.assertTrue(
            self.store.answer_household_change(
                *(await self.request(1, RECURRING)), True
            )
        )
        updates = self.store.household_updates()
        self.assertEqual(updates.pantry(pantry).confirmed, [])
        self.assertEqual(
            updates.unavailable_away_dishes(updates.pantry(pantry)), ["미역국"]
        )
        self.assertTrue(
            self.store.answer_household_change(
                *(await self.request(2, "집에 미역국이 남았어요")), True
            )
        )
        updated = Store(self.path).household_updates()
        self.assertEqual(updated.pantry(pantry).confirmed, ["미역국"])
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
            self.assertIn("유부초밥키트", self.store.household_updates().inventory)

    async def test_fictional_replay_excludes_outside_soup_and_uses_confirmed_kit(self):
        when = datetime.fromisoformat("2026-12-14T17:00:00+09:00")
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
