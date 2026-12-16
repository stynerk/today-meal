import asyncio
import json
import os
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import discord
from langchain_core.messages import AIMessage

from meal_alert.__main__ import SAMPLE, ConfigurationError, external_path
from meal_alert.decision import ReplayModel, replay_model
from meal_alert.delivery import DeliverySkipped, dispatch_pending
from meal_alert.discord_bot import MealBot, MealButton, buttons_for, meal_recipe
from meal_alert.domain import (
    KST,
    Household,
    MealEvent,
    MealProposal,
    MealRevision,
    breakfast_reminder_at,
)
from meal_alert.service import MealService, ProposalUnavailable, build_payload
from meal_alert.state import BREAKFAST_REMINDER, Store

WHEN = datetime(2026, 12, 14, 17, 30, tzinfo=KST)
TONIGHT = WHEN.replace(hour=22, minute=0)


def meal_event(when: datetime = WHEN) -> MealEvent:
    event = MealEvent.matching(when)
    if event is None:
        raise AssertionError("test requires a valid schedule event")
    return event


class ScheduleTests(unittest.TestCase):
    def test_seoul_slots_are_independent_of_host_timezone(self):
        friday = TONIGHT.replace(day=18)
        saturday = WHEN.replace(day=19)
        sunday = TONIGHT.replace(day=20)
        monday = WHEN.replace(day=21, hour=7)
        try:
            with patch.dict(os.environ, {"TZ": "America/Los_Angeles"}):
                time.tzset()
                west_coast = ZoneInfo("America/Los_Angeles")
                breakfast = meal_event(friday.astimezone(west_coast))
                self.assertEqual(
                    (breakfast.meal, breakfast.meal_date, breakfast.scheduled_at),
                    ("breakfast", saturday.date(), friday),
                )
                dinner = meal_event(saturday.astimezone(UTC))
                self.assertEqual(
                    (dinner.meal, dinner.meal_date, dinner.scheduled_at),
                    ("dinner", saturday.date(), saturday),
                )
                self.assertEqual(
                    meal_event(sunday.astimezone(UTC)).meal_date, monday.date()
                )
                for at in (monday, monday.replace(day=19), monday.replace(day=20)):
                    self.assertEqual(
                        breakfast_reminder_at(at.astimezone(west_coast)), at
                    )
                    self.assertIsNone(MealEvent.matching(at.astimezone(west_coast)))
        finally:
            time.tzset()
        self.assertEqual(breakfast.following(), dinner)
        self.assertEqual(
            dinner.following().scheduled_at, saturday.replace(hour=22, minute=0)
        )

    def test_only_proposal_slots_match(self):
        self.assertEqual(
            meal_event(WHEN.replace(second=59, microsecond=313)).scheduled_at, WHEN
        )
        for hour, minute in ((7, 29), (7, 31), (17, 0), (17, 31), (22, 30), (12, 0)):
            with self.subTest(hour=hour, minute=minute):
                self.assertIsNone(
                    MealEvent.matching(WHEN.replace(hour=hour, minute=minute))
                )
        with self.assertRaises(ValueError):
            MealEvent.matching(WHEN.replace(tzinfo=None))

    def test_inventory_and_shopping_horizon_classification(self):
        household = Household.model_validate(
            {
                "pantry": {
                    "confirmed": ["완두콩"],
                    "uncertain": ["버섯"],
                    "freezer": ["콩"],
                },
                "preferences": [],
                "upcoming_needs": [
                    {"name": "감자", "needed_on": "2026-12-15"},
                    {"name": "양파", "needed_on": "2026-12-16"},
                    {"name": "우유", "needed_on": "2026-12-18"},
                    {"name": "완두콩", "needed_on": "2026-12-15"},
                    {"name": "버섯", "needed_on": "2026-12-15"},
                    {"name": "사과", "needed_on": "2026-12-12"},
                ],
            }
        )
        dish = MealProposal(
            menu="콩 요리",
            reason="있는 콩을 써요.",
            minutes=5,
            steps=["콩을 익혀요."],
            ingredients=["콩", "버섯"],
        )
        output = build_payload(dish, meal_event(), household, {"양파"})
        self.assertEqual(output["available"], ["콩"])
        self.assertEqual(output["uncertain"], ["버섯"])
        self.assertEqual([item["name"] for item in output["shopping_items"]], ["감자"])

    def test_private_paths_reject_repository_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repository = root / "checkout"
            (repository / ".git").mkdir(parents=True)
            data = repository / "data"
            data.mkdir()
            link = root / "link"
            link.symlink_to(data, target_is_directory=True)

            self.assertEqual(external_path(root), root)
            with self.assertRaises(ConfigurationError):
                external_path(data)
            with self.assertRaises(ConfigurationError):
                external_path(link)


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.store = Store(self.path / "test.sqlite3")
        self.service = MealService(
            self.store,
            SAMPLE,
            lambda event, alternate: replay_model(event, alternate, shopping=True),
            mode="replay",
        )
        self.delivered: list[tuple[dict[str, Any], str]] = []

    async def send(self, record: dict[str, Any], body: str) -> int:
        self.delivered.append((record, body))
        return 1000 + record["id"]

    def last_ids(self) -> tuple[int, int]:
        record, _ = self.delivered[-1]
        return record["proposal_id"], 1000 + record["id"]

    async def propose(self, when: datetime = WHEN) -> tuple[int, int]:
        self.assertTrue(
            await asyncio.to_thread(self.service.scheduled, meal_event(when))
        )
        await dispatch_pending(self.store, self.send)
        return self.last_ids()

    def actions(self) -> list[str]:
        return [row["action"] for row in self.store.audit()]

    async def test_approval_is_separate_message_and_idempotent(self):
        proposal, menu_message = await self.propose()
        self.assertIn("12월 14일 [저녁] 감자 수프", self.delivered[-1][1])
        self.assertFalse(self.service.action("approve", proposal, menu_message))
        self.assertEqual(self.store.shopping(), [])
        self.assertTrue(self.service.action("accept", proposal, menu_message))
        self.assertFalse(self.service.action("accept", proposal, menu_message))
        self.assertEqual(self.store.shopping(), [])
        await dispatch_pending(self.store, self.send)
        self.assertIn("장보기 목록에 담을까요?", self.delivered[-1][1])
        proposal, shopping_message = self.last_ids()
        actions = await asyncio.gather(
            asyncio.to_thread(
                self.service.action, "approve", proposal, shopping_message
            ),
            asyncio.to_thread(
                self.service.action, "approve", proposal, shopping_message
            ),
        )
        self.assertEqual(sorted(actions), [False, True])
        self.assertFalse(self.service.action("decline", proposal, shopping_message))
        self.assertEqual(
            self.store.shopping(), [{"name": "우유", "needed_on": "2026-12-14"}]
        )
        self.assertEqual(self.actions().count("shopping_approved"), 1)
        tool_calls = [
            row["details"]
            for row in self.store.audit()
            if row["action"] == "tool_called"
        ]
        self.assertEqual(
            [row["tool"] for row in tool_calls], ["read_household", "MealProposal"]
        )
        self.assertIn("preferences", tool_calls[0]["result"])

    async def test_decline_does_not_add_items(self):
        self.assertTrue(self.service.action("accept", *await self.propose()))
        await dispatch_pending(self.store, self.send)
        self.assertTrue(self.service.action("decline", *self.last_ids()))
        self.assertFalse(self.service.action("approve", *self.last_ids()))
        self.assertEqual(self.store.shopping(), [])
        self.assertIn("shopping_declined", self.actions())

    async def test_skip_is_silent_and_cannot_be_reversed_by_stale_button(self):
        ids = await self.propose()
        self.assertTrue(self.service.action("skip", *ids))
        self.assertFalse(self.service.action("accept", *ids))
        await dispatch_pending(self.store, self.send)
        self.assertEqual(len(self.delivered), 1)
        self.assertEqual(self.store.audit()[-1]["details"]["reason"], "오늘은 안 해요")

    async def test_alternate_uses_history_and_rejects_previous_message(self):
        initial = await self.propose(TONIGHT)
        self.assertIn("12월 15일 [아침] 배와 오트밀", self.delivered[-1][1])
        self.assertEqual(self.delivered[-1][0]["payload"]["minutes"], 10)
        self.assertTrue(
            await asyncio.to_thread(self.service.action, "alternate", *initial)
        )
        await dispatch_pending(self.store, self.send)
        self.assertIn("감자 양파 해시", self.delivered[-1][1])
        self.assertEqual(self.delivered[-1][0]["payload"]["minutes"], 10)
        self.assertFalse(self.service.action("accept", *initial))
        self.assertTrue(self.service.action("accept", *self.last_ids()))
        reads = [
            row["details"]["result"]
            for row in self.store.audit()
            if row["details"].get("tool") == "read_household"
        ]
        self.assertEqual(reads[1]["excluded_menus"], ["배와 오트밀"])
        self.assertEqual(
            self.store.previous(meal_event().key)[0],
            [
                {"menu": "감자 양파 해시", "state": "accepted"},
                {"menu": "배와 오트밀", "state": "replaced"},
            ],
        )

    async def test_duplicate_dinner_event_does_not_send_or_read_twice(self):
        event = meal_event()
        runs = await asyncio.gather(
            *(asyncio.to_thread(self.service.scheduled, event) for _ in range(3))
        )
        self.assertEqual(sorted(runs), [False, False, True])
        await dispatch_pending(self.store, self.send)
        self.assertEqual(len(self.delivered), 1)
        self.assertEqual(self.actions().count("event_received"), 1)

    async def test_model_failure_does_not_send_or_leak_details(self):
        with patch.object(
            self.service, "model", side_effect=OSError("private-provider-detail")
        ):
            self.assertFalse(
                await asyncio.to_thread(self.service.scheduled, meal_event())
            )
        await dispatch_pending(self.store, self.send)
        self.assertEqual(self.delivered, [])
        self.assertEqual(self.actions(), ["event_received", "held"])
        self.assertNotIn("private-provider-detail", json.dumps(self.store.audit()))

    @staticmethod
    def duration_model(minutes: int, *, revision: bool = False) -> ReplayModel:
        recipe_type = MealRevision if revision else MealProposal
        recipe = recipe_type(
            menu="배와 감자",
            reason="있는 재료를 써요.",
            minutes=minutes,
            steps=["감자를 익혀요.", "배를 곁들여요."],
            ingredients=["감자", "배"],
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
                            "name": recipe_type.__name__,
                            "args": recipe.model_dump(mode="json"),
                            "id": "proposal",
                        }
                    ],
                ),
            ]
        )

    async def test_slow_weekday_breakfast_is_held_but_weekend_and_dinner_are_allowed(
        self,
    ):
        with patch.object(
            self.service, "model", side_effect=lambda *_: self.duration_model(11)
        ):
            self.assertFalse(self.service.scheduled(meal_event(TONIGHT)))
            self.assertIn("10분", self.store.audit()[-1]["details"]["reason"])
            self.assertIsNone(self.store.take_delivery())
            self.assertTrue(self.service.scheduled(meal_event()))
            self.assertTrue(self.service.scheduled(meal_event(TONIGHT.replace(day=18))))
        await dispatch_pending(self.store, self.send)
        self.assertEqual(
            [record["payload"]["minutes"] for record, _ in self.delivered], [11, 11]
        )

    async def test_slow_breakfast_alternate_and_revision_leave_original_offer(self):
        proposal, message = await self.propose(TONIGHT)
        with (
            patch.object(self.service, "model", return_value=self.duration_model(11)),
            self.assertRaises(ProposalUnavailable),
        ):
            self.service.action("alternate", proposal, message)
        with (
            patch.object(
                self.service,
                "model",
                return_value=self.duration_model(11, revision=True),
            ),
            self.assertRaises(ProposalUnavailable),
        ):
            self.service.text_reply(message, 9001, "감자도 곁들여 주세요.")
        await dispatch_pending(self.store, self.send)
        self.assertEqual(len(self.delivered), 1)
        self.assertTrue(self.service.action("accept", proposal, message))

    async def test_accepted_replacement_gets_one_short_reminder_with_no_model_call(
        self,
    ):
        original = await self.propose(TONIGHT)
        self.assertTrue(self.service.action("alternate", *original))
        await dispatch_pending(self.store, self.send)
        replacement = self.last_ids()
        self.assertNotEqual(original, replacement)
        self.assertTrue(self.service.action("accept", *replacement))
        await dispatch_pending(self.store, self.send)
        before = len(self.delivered)
        at = (TONIGHT + timedelta(days=1)).replace(hour=7, minute=30)
        with (
            patch.object(self.service, "model") as model,
            patch.object(self.service, "household") as household,
        ):
            outcomes = await asyncio.gather(
                *(
                    asyncio.to_thread(
                        self.store.queue_breakfast_reminder, at, mode="replay"
                    )
                    for _ in range(3)
                )
            )
            self.assertEqual(sorted(outcomes), [False, False, True])
            await dispatch_pending(self.store, self.send)
            model.assert_not_called()
            household.assert_not_called()
        self.assertEqual(len(self.delivered), before + 1)
        report, content = self.delivered[-1]
        self.assertEqual(report["kind"], BREAKFAST_REMINDER)
        self.assertEqual(report["proposal_id"], replacement[0])
        self.assertIn(report["payload"]["menu"], content)
        self.assertIn(report["payload"]["steps"][0], content)
        self.assertNotIn(report["payload"]["reason"], content)
        self.assertFalse(
            self.service.action("skip", report["proposal_id"], 1000 + report["id"])
        )

    async def test_unanswered_reminder_buttons_share_original_proposal_state(self):
        original = await self.propose(TONIGHT)
        at = (TONIGHT + timedelta(days=1)).replace(hour=7, minute=30)
        self.assertTrue(self.store.queue_breakfast_reminder(at, mode="replay"))
        self.service.mode = "live"
        bot = MealBot(self.service, channel_id=99, owner_id=88)
        self.addAsyncCleanup(bot.close)
        channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=1200)))
        with (
            patch.object(bot, "private_channel", return_value=channel),
            patch("meal_alert.discord_bot.datetime") as clock,
            patch("meal_alert.service.datetime") as service_clock,
        ):
            clock.now.return_value = service_clock.now.return_value = at
            await dispatch_pending(self.store, bot.send_meal)
            view = channel.send.call_args.kwargs["view"]
            self.assertEqual(
                [item.item.label for item in view.children],
                ["이대로 할게요", "다른 메뉴", "오늘은 안 해요"],
            )
            self.assertIn("어젯밤 아침 제안", channel.send.call_args.args[0])
            self.assertIn(
                "[레시피 검색](<https://www.10000recipe.com/",
                channel.send.call_args.args[0],
            )
            self.assertTrue(self.service.action("accept", original[0], 1200))
            self.assertFalse(self.service.action("skip", *original))

    async def test_skip_after_reminder_claim_stops_delivery_and_records_reason(self):
        original = await self.propose(TONIGHT)
        at = (TONIGHT + timedelta(days=1)).replace(hour=7, minute=30)
        self.assertTrue(self.store.queue_breakfast_reminder(at, mode="replay"))
        reminder = self.store.take_delivery()
        assert reminder is not None
        self.assertTrue(self.service.action("skip", *original))
        bot = MealBot(self.service, channel_id=99, owner_id=88)
        self.addAsyncCleanup(bot.close)
        channel = SimpleNamespace(send=AsyncMock())
        with (
            patch.object(bot, "private_channel", return_value=channel),
            self.assertRaises(DeliverySkipped),
        ):
            await bot.send_meal(reminder, "아침 리마인드")
        channel.send.assert_not_awaited()
        self.assertFalse(self.store.queue_breakfast_reminder(at, mode="replay"))

    async def test_missing_previous_delivery_holds_reminder_once(self):
        event = meal_event(TONIGHT)
        self.assertTrue(self.service.scheduled(event))
        at = (TONIGHT + timedelta(days=1)).replace(hour=7, minute=30)
        self.assertFalse(self.store.queue_breakfast_reminder(at, mode="replay"))
        self.assertFalse(self.store.queue_breakfast_reminder(at, mode="replay"))
        decisions = [
            row
            for row in self.store.audit()
            if row["event_key"] == f"{event.key}-reminder"
        ]
        self.assertEqual(
            [row["action"] for row in decisions],
            ["breakfast_reminder_received", "held"],
        )
        self.assertIn("보낸", decisions[-1]["details"]["reason"])

    async def test_live_night_before_breakfast_and_morning_replacement_send(self):
        self.assertTrue(self.service.scheduled(meal_event(TONIGHT)))
        self.service.mode = "live"
        bot = MealBot(self.service, channel_id=99, owner_id=88)
        self.addAsyncCleanup(bot.close)
        channel = SimpleNamespace(
            send=AsyncMock(
                side_effect=[
                    SimpleNamespace(id=1200),
                    SimpleNamespace(id=1201),
                ]
            )
        )
        with (
            patch.object(bot, "private_channel", return_value=channel),
            patch("meal_alert.discord_bot.datetime") as clock,
            patch("meal_alert.service.datetime") as service_clock,
        ):
            clock.now.return_value = TONIGHT + timedelta(minutes=1)
            await dispatch_pending(self.store, bot.send_meal)
            self.assertEqual(
                channel.send.call_args.kwargs["view"].children[-1].item.label,
                "내일은 안 해요",
            )
            morning = (TONIGHT + timedelta(days=1)).replace(hour=7, minute=30)
            clock.now.return_value = service_clock.now.return_value = morning
            self.assertTrue(self.service.action("alternate", 1, 1200))
            await dispatch_pending(self.store, bot.send_meal)
            self.assertEqual(channel.send.await_count, 2)
            self.assertIn("12월 15일 [아침]", channel.send.call_args.args[0])

    async def test_structured_proposal_without_read_cannot_send(self):
        dish = MealProposal(
            menu="콩 요리",
            reason="콩을 써요.",
            minutes=5,
            steps=["익혀요."],
            ingredients=["콩"],
        )
        model = ReplayModel(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "MealProposal",
                            "args": dish.model_dump(mode="json"),
                            "id": "proposal",
                        }
                    ],
                )
            ]
        )
        with patch.object(self.service, "model", return_value=model):
            self.assertFalse(
                await asyncio.to_thread(self.service.scheduled, meal_event())
            )
        self.assertEqual(self.actions(), ["event_received", "held"])
        self.assertIsNone(self.store.take_delivery())

    async def test_model_alternate_failure_leaves_original_acknowledgeable(self):
        ids = await self.propose()
        with (
            patch.object(self.service, "model", side_effect=OSError("provider")),
            self.assertRaises(ProposalUnavailable),
        ):
            await asyncio.to_thread(self.service.action, "alternate", *ids)
        self.assertTrue(self.service.action("skip", *ids))

    async def test_planned_skip_holds_without_read_or_notification(self):
        household = json.loads(SAMPLE.read_text())
        household["skip_meals"].append(
            {"date": "2026-12-14", "meal": "dinner", "reason": "외식"}
        )
        path = self.path / "household.json"
        path.write_text(json.dumps(household))
        self.service.household_path = path
        self.assertFalse(await asyncio.to_thread(self.service.scheduled, meal_event()))
        self.assertEqual(self.actions(), ["event_received", "held"])
        self.assertIsNone(self.store.take_delivery())

    async def test_delivery_failure_or_interruption_avoids_duplicate_send(self):
        self.assertTrue(await asyncio.to_thread(self.service.scheduled, meal_event()))
        send = AsyncMock(side_effect=TimeoutError("uncertain"))
        await dispatch_pending(self.store, send)
        await dispatch_pending(self.store, send)
        self.assertEqual(send.await_count, 1)
        self.assertEqual(self.actions()[-1], "held")
        self.assertTrue(
            await asyncio.to_thread(self.service.scheduled, meal_event(TONIGHT))
        )
        taken = self.store.take_delivery()
        self.assertIsNotNone(taken)
        with self.store.transaction() as db:
            db.execute(
                "UPDATE outbox SET attempted_at = ? WHERE state = 'sending'",
                ((datetime.now(UTC) - timedelta(minutes=5)).isoformat(),),
            )
        await dispatch_pending(self.store, send)
        self.assertEqual(send.await_count, 1)
        self.assertIn("중단", self.store.audit()[-1]["details"]["reason"])

    async def test_restart_does_not_send_stale_meals_and_keeps_household_prompts(self):
        friday = WHEN.replace(day=18)
        saturday = friday + timedelta(days=1)
        old_slot = MealEvent(
            scheduled_at=friday.replace(hour=22, minute=0),
            meal="breakfast",
            meal_date=saturday.date(),
        )
        self.assertTrue(self.service.scheduled(meal_event(friday)))
        self.assertTrue(self.service.scheduled(old_slot))
        self.assertTrue(
            self.service.handle_text(42, "집에 감자가 있어요", today=saturday.date())
        )
        self.service.store = Store(self.store.path)
        self.service.mode = "live"
        bot = MealBot(self.service, channel_id=99, owner_id=88)
        self.addAsyncCleanup(bot.close)
        channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=1200)))
        with (
            patch.object(bot, "private_channel", return_value=channel),
            patch("meal_alert.discord_bot.datetime") as clock,
        ):
            clock.now.return_value = saturday
            await dispatch_pending(self.service.store, bot.send_meal)
            channel.send.assert_awaited_once()
            self.assertIn("감자", channel.send.call_args.args[0])
            held = [row for row in self.store.audit() if row["action"] == "held"]
            self.assertEqual(
                [row["event_key"] for row in held],
                [meal_event(friday).key, old_slot.key],
            )
            self.assertTrue(
                all("발송하지 않았어요" in row["details"]["reason"] for row in held)
            )

            monday = friday + timedelta(days=3)
            self.assertTrue(self.service.scheduled(meal_event(monday)))
            clock.now.return_value = monday + timedelta(minutes=2)
            channel.send.return_value = SimpleNamespace(id=1201)
            await dispatch_pending(self.service.store, bot.send_meal)
            self.assertEqual(channel.send.await_count, 2)
            self.assertIn("감자 수프", channel.send.call_args.args[0])

            tuesday = monday + timedelta(days=1)
            legacy_dinner = MealEvent(
                scheduled_at=tuesday.replace(minute=0),
                meal="dinner",
                meal_date=tuesday.date(),
            )
            self.assertTrue(self.service.scheduled(legacy_dinner))
            clock.now.return_value = tuesday
            await dispatch_pending(self.service.store, bot.send_meal)
            self.assertEqual(channel.send.await_count, 2)
            self.assertIn(
                "발송하지 않았어요", self.store.audit()[-1]["details"]["reason"]
            )
            self.assertEqual(legacy_dinner.key, meal_event(tuesday).key)

    async def test_long_discord_meal_keeps_recipe_as_link_button(self):
        view = buttons_for(1, "menu")
        content = "가" * 1900
        menu = "한글 + & 메뉴" * 4
        actual, updated = meal_recipe(content, menu, view)
        self.assertEqual(actual, content)
        self.assertIs(updated, view)
        link = view.children[-1]
        assert isinstance(link, discord.ui.Button) and link.url is not None
        self.assertEqual(link.label, "레시피 검색")
        self.assertEqual(parse_qs(urlsplit(link.url).query), {"q": [menu]})

    async def test_discord_buttons_and_user_channel_guards(self):
        view = buttons_for(1, "menu")
        self.assertTrue(view.is_persistent())
        self.assertEqual(
            [
                child.item.label
                for child in view.children
                if isinstance(child, MealButton)
            ],
            [
                "이대로 할게요",
                "다른 메뉴",
                "오늘은 안 해요",
            ],
        )
        client = Mock(spec=MealBot)
        client.owner_id = 1
        client.channel_id = 2
        client.meals = self.service
        interaction = Mock(spec=discord.Interaction)
        interaction.client = client
        interaction.response.send_message = AsyncMock()
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        interaction.message.id = 43
        button = MealButton(1, "approve")
        for user, channel in ((8, 2), (1, 8)):
            interaction.user.id, interaction.channel_id = user, channel
            await button.callback(interaction)
            interaction.response.send_message.assert_awaited_with(
                "이 제안에 답할 권한이 없어요.", ephemeral=True
            )
        interaction.user.id, interaction.channel_id = 1, 2
        await button.callback(interaction)
        interaction.response.defer.assert_awaited_once()
        interaction.followup.send.assert_awaited_once_with(
            "이미 처리됐거나 지난 제안이에요.", ephemeral=True
        )
        self.assertEqual(self.store.shopping(), [])
