import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import discord

from meal_alert.__main__ import CORRECTION_SAMPLE
from meal_alert.decision import preference_candidate
from meal_alert.delivery import dispatch_pending
from meal_alert.discord_bot import MealBot, button_choices
from meal_alert.domain import KST, MealCorrection, MealEvent, MealProposal, MealRevision
from meal_alert.replay_correction import (
    DURABLE_REPLY,
    SEPARATE_BROCCOLI,
    TEMPORARY_REPLY,
    CorrectionReplayModel,
)
from meal_alert.service import MealService, ProposalUnavailable
from meal_alert.state import Store


def scheduled_event(hour: int) -> MealEvent:
    event = MealEvent.matching(
        datetime(2026, 12, 14 if hour == 17 else 15, hour, 30, tzinfo=KST)
    )
    assert event is not None
    return event


class PreferenceValidationTests(unittest.TestCase):
    def test_one_off_stays_one_off_even_if_evidence_omits_the_time_word(self):
        original = MealProposal(
            menu="덮밥",
            reason="있는 재료를 써요.",
            minutes=10,
            steps=["재료를 익혀요."],
            ingredients=["밥"],
        )
        revision = MealRevision(
            **original.model_dump(),
            preference=SEPARATE_BROCCOLI,
            preference_evidence="브로콜리를 따로 담아",
        )
        self.assertIsNone(
            preference_candidate(revision, MealCorrection(TEMPORARY_REPLY, original))
        )
        self.assertIsNone(
            preference_candidate(
                revision, MealCorrection("애호박도 써 주세요.", original)
            )
        )
        revision.preference_evidence = "브로콜리는 늘 따로"
        mixed = MealCorrection("브로콜리는 늘 따로, 오늘은 양파도 빼 주세요.", original)
        self.assertEqual(preference_candidate(revision, mixed), SEPARATE_BROCCOLI)


class CorrectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "meal.sqlite3"
        self.store = Store(self.path)
        self.service = MealService(
            self.store,
            CORRECTION_SAMPLE,
            lambda event, _alternate: CorrectionReplayModel(
                follow_up=event.meal == "breakfast", breakfast=event.meal == "breakfast"
            ),
            mode="replay",
        )
        self.sent: list[tuple[dict[str, Any], str, int]] = []

    async def send(self, message: dict[str, Any], content: str) -> int:
        message_id = 1000 + message["id"]
        self.sent.append((message, content, message_id))
        return message_id

    async def flush(self):
        await dispatch_pending(self.store, self.send)

    async def start(self) -> int:
        self.assertTrue(self.service.scheduled(scheduled_event(17)))
        await self.flush()
        return self.sent[-1][2]

    async def revise(self, original_id: int, reply: str = DURABLE_REPLY):
        self.assertTrue(self.service.text_reply(original_id, 9001, reply))
        await self.flush()
        return self.sent[-1]

    async def next_meal(self) -> tuple[list[str], str]:
        event = scheduled_event(7)
        self.assertTrue(self.service.scheduled(event))
        await self.flush()
        reads = [
            entry["details"]["result"]
            for entry in self.store.audit()
            if entry["event_key"] == event.key
            and entry["details"].get("tool") == "read_household"
        ]
        self.assertEqual(len(reads), 1)
        self.assertNotIn("correction", reads[0])
        return reads[0]["preferences"], self.sent[-1][1]

    async def test_correction_reuses_title_and_remembered_choice_changes_next_recipe(
        self,
    ):
        original = await self.start()
        message, content, revised = await self.revise(original)
        payload = message["payload"]
        self.assertEqual(payload["menu"], self.sent[0][0]["payload"]["menu"])
        self.assertEqual(payload["missing"], ["단호박"])
        self.assertNotIn("단호박", payload["available"])
        self.assertNotIn(DURABLE_REPLY, content)
        self.assertNotIn("preference_evidence", payload)
        self.assertIn(SEPARATE_BROCCOLI, content)
        self.assertEqual(
            [label for _, label in button_choices("menu", True)],
            ["이대로 할게요", "다른 메뉴", "오늘은 안 해요", "기억하기", "이번만"],
        )
        self.assertEqual(self.store.preferences(), [])
        self.assertFalse(
            self.service.action("remember", message["proposal_id"], original)
        )
        self.assertTrue(
            self.service.action("remember", message["proposal_id"], revised)
        )
        self.assertFalse(self.service.action("once", message["proposal_id"], revised))
        self.assertEqual(Store(self.path).preferences(), [SEPARATE_BROCCOLI])
        self.assertEqual(self.store.shopping(), [])
        reads, recipe = await self.next_meal()
        self.assertIn(SEPARATE_BROCCOLI, reads)
        self.assertIn("두부 양파 덮밥과 데친 브로콜리", recipe)
        self.assertIn("브로콜리를 데쳐 별도 접시에 내요.", recipe)
        trace = {entry["action"]: entry["details"] for entry in self.store.audit()}
        self.assertEqual(trace["text_reply_received"]["reply"], DURABLE_REPLY)
        self.assertEqual(trace["menu_revised"]["reason"], payload["reason"])
        self.assertEqual(
            trace["preference_remembered"]["preference"], SEPARATE_BROCCOLI
        )

    async def test_once_is_not_read_in_the_next_decision(self):
        message, _, revised = await self.revise(await self.start())
        self.assertTrue(self.service.action("once", message["proposal_id"], revised))
        self.assertFalse(
            self.service.action("remember", message["proposal_id"], revised)
        )
        reads, recipe = await self.next_meal()
        self.assertNotIn(SEPARATE_BROCCOLI, reads)
        self.assertIn("양파 브로콜리 덮밥", recipe)
        self.assertIn("브로콜리를 밥에 섞어요.", recipe)
        self.assertIn(
            "preference_declined", [item["action"] for item in self.store.audit()]
        )

    async def test_pending_choice_is_not_read_in_the_next_decision(self):
        await self.revise(await self.start())
        reads, recipe = await self.next_meal()
        self.assertNotIn(SEPARATE_BROCCOLI, reads)
        self.assertIn("브로콜리를 밥에 섞어요.", recipe)

    async def test_concurrent_preference_choices_take_effect_once(self):
        message, _, revised = await self.revise(await self.start())
        proposal_id = message["proposal_id"]
        remember, once = await asyncio.gather(
            asyncio.to_thread(self.service.action, "remember", proposal_id, revised),
            asyncio.to_thread(self.service.action, "once", proposal_id, revised),
        )
        self.assertNotEqual(remember, once)
        self.assertEqual(
            self.store.preferences(), [SEPARATE_BROCCOLI] if remember else []
        )
        votes = [
            row["action"]
            for row in self.store.audit()
            if row["action"] in {"preference_remembered", "preference_declined"}
        ]
        self.assertEqual(
            votes, ["preference_remembered" if remember else "preference_declined"]
        )

    async def test_one_off_has_three_buttons_and_does_not_offer_preference(self):
        message, content, revised = await self.revise(
            await self.start(), TEMPORARY_REPLY
        )
        self.assertIn("브로콜리를 데쳐 별도 접시에 내요.", content)
        self.assertNotIn("기억할까요", content)
        self.assertFalse(
            self.service.action("remember", message["proposal_id"], revised)
        )
        reads, recipe = await self.next_meal()
        self.assertNotIn(SEPARATE_BROCCOLI, reads)
        self.assertIn("브로콜리를 밥에 섞어요.", recipe)

    async def test_same_message_and_replaced_target_are_idempotent(self):
        original = await self.start()
        results = await asyncio.gather(
            asyncio.to_thread(self.service.text_reply, original, 9001, DURABLE_REPLY),
            asyncio.to_thread(self.service.text_reply, original, 9001, DURABLE_REPLY),
        )
        await self.flush()
        self.assertEqual(sorted(results), [False, True])
        self.assertFalse(self.service.text_reply(original, 9002, DURABLE_REPLY))
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(
            sum(row["action"] == "text_reply_received" for row in self.store.audit()), 1
        )

    async def test_model_failure_keeps_previous_proposal_open(self):
        original = await self.start()
        proposal_id = self.sent[-1][0]["proposal_id"]
        with (
            patch.object(
                self.service,
                "model",
                side_effect=TimeoutError("private provider response"),
            ),
            self.assertRaises(ProposalUnavailable),
        ):
            self.service.text_reply(original, 9001, DURABLE_REPLY)
        await self.flush()
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.service.action("accept", proposal_id, original))
        self.assertNotIn("private provider response", str(self.store.audit()))

    async def test_legacy_db_and_preexisting_three_buttons_survive_upgrade(self):
        original = await self.start()
        proposal_id = self.sent[-1][0]["proposal_id"]
        with self.store.transaction(write=True) as db:
            db.execute("DROP TABLE correction_receipts")
            db.execute("DROP TABLE preference_choices")
        self.service.store = Store(self.path)
        self.assertEqual(self.service.store.preferences(), [])
        self.assertTrue(self.service.action("skip", proposal_id, original))

    async def test_discord_ignores_unrelated_messages_before_text_processing(self):
        bot = MealBot(self.service, channel_id=99, owner_id=88)
        self.addAsyncCleanup(bot.close)
        self.assertTrue(bot.intents.guild_messages)
        self.assertTrue(bot.intents.message_content)
        channel = SimpleNamespace(id=99, send=AsyncMock())
        reference = SimpleNamespace(channel_id=99, message_id=1001)
        original = {
            "id": 9001,
            "author": SimpleNamespace(id=88, bot=False),
            "channel": channel,
            "reference": reference,
            "content": DURABLE_REPLY,
            "type": discord.MessageType.reply,
        }
        invalid = [
            {"author": SimpleNamespace(id=87, bot=False)},
            {"author": SimpleNamespace(id=88, bot=True)},
            {"channel": SimpleNamespace(id=98)},
            {"reference": SimpleNamespace(channel_id=98, message_id=1001)},
            {"reference": None},
            {"type": discord.MessageType.default},
            {"content": "   "},
        ]
        with (
            patch.object(bot, "private_channel", return_value=channel) as scope,
            patch.object(self.service, "text_reply", return_value=True) as process,
        ):
            for change in invalid:
                await bot.on_message(
                    cast(discord.Message, SimpleNamespace(**(original | change)))
                )
            scope.assert_not_called()
            process.assert_not_called()
            await bot.on_message(cast(discord.Message, SimpleNamespace(**original)))
            process.assert_called_once_with(1001, 9001, DURABLE_REPLY)

    async def test_discord_authorized_reply_reaches_actual_read_and_delivery(self):
        first = await self.start()
        bot = MealBot(self.service, channel_id=99, owner_id=88)
        self.addAsyncCleanup(bot.close)
        message = cast(
            discord.Message,
            SimpleNamespace(
                id=9001,
                author=SimpleNamespace(id=88, bot=False),
                channel=SimpleNamespace(id=99),
                reference=SimpleNamespace(channel_id=99, message_id=first),
                content=DURABLE_REPLY,
                type=discord.MessageType.reply,
            ),
        )
        with (
            patch.object(bot, "private_channel", Mock()),
            patch.object(bot, "send_meal", self.send),
        ):
            await bot.on_message(message)
        self.assertEqual(len(self.sent), 2)
        self.assertIn(SEPARATE_BROCCOLI, self.sent[-1][1])
        with (
            patch.object(bot, "private_channel", Mock()),
            patch.object(bot, "send_meal", self.send),
        ):
            await bot.on_message(message)
        self.assertEqual(len(self.sent), 2)
        self.assertNotIn(
            "household_clarification_requested",
            [row["action"] for row in self.store.audit()],
        )
