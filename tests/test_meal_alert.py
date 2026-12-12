import asyncio
import json
import tempfile
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import discord
from langchain_core.messages import AIMessage

from meal_alert.__main__ import SAMPLE, ConfigurationError, external_path
from meal_alert.decision import ReplayModel, replay_model
from meal_alert.delivery import dispatch_pending
from meal_alert.discord_bot import MealBot, MealButton, buttons_for
from meal_alert.domain import KST, Household, MealEvent, MealProposal
from meal_alert.service import MealService, ProposalUnavailable, build_payload
from meal_alert.state import Store

WHEN = datetime(2026, 12, 13, 17, tzinfo=KST)


def meal_event(when: datetime = WHEN) -> MealEvent:
    event = MealEvent.matching(when)
    if event is None:
        raise AssertionError("test requires a valid schedule event")
    return event


class ScheduleTests(unittest.TestCase):
    def test_korean_time_dinner_and_next_day_breakfast(self):
        self.assertEqual(meal_event(WHEN.astimezone(UTC)).meal_date, date(2026, 12, 13))
        breakfast = meal_event(WHEN.replace(hour=22).astimezone(UTC))
        self.assertEqual(
            (breakfast.meal, breakfast.meal_date), ("breakfast", date(2026, 12, 14))
        )
        self.assertIsNone(MealEvent.matching(WHEN.replace(minute=1)))
        self.assertIsNone(MealEvent.matching(WHEN.replace(hour=11)))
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
                    {"name": "우유", "needed_on": "2026-12-17"},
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
        with self.assertRaises(ConfigurationError):
            external_path(Path(__file__).parent)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "link"
            target.symlink_to(Path(__file__).parent.absolute())
            with self.assertRaises(ConfigurationError):
                external_path(target)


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
        self.assertIn("12월 13일 저녁 · 감자 수프", self.delivered[-1][1])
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
            self.store.shopping(), [{"name": "우유", "needed_on": "2026-12-13"}]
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
        initial = await self.propose(WHEN.replace(hour=22))
        self.assertIn("12월 14일 아침 · 배와 오트밀", self.delivered[-1][1])
        self.assertTrue(
            await asyncio.to_thread(self.service.action, "alternate", *initial)
        )
        await dispatch_pending(self.store, self.send)
        self.assertIn("감자 양파 해시", self.delivered[-1][1])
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

    async def test_duplicate_17_event_does_not_send_or_read_twice(self):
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
            {"date": "2026-12-13", "meal": "dinner", "reason": "외식"}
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
            await asyncio.to_thread(
                self.service.scheduled, meal_event(WHEN.replace(hour=22))
            )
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
