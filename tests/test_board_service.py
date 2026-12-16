import json
import unittest
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from uuid import UUID

from meal_alert.board_service import BoardService
from meal_alert.domain import KST, MealEvent
from meal_alert.notion_board import BoardComment, BoardRow, NotionBoardError, rich_text
from meal_alert.replay import SAMPLE
from meal_alert.service import MealService
from meal_alert.state import Store
from meal_alert.weekly_plan import WeeklyPlan, replay_weekly_model

START = date(2026, 12, 17)
NOW = datetime(2026, 12, 17, 8, tzinfo=KST)
MEMBER = str(UUID(int=1))


class FakeBoard:
    def __init__(self):
        self.rows: dict[str, BoardRow] = {}
        self.calls: list[tuple[date | None, date | None]] = []
        self.synced: list[tuple[WeeklyPlan, WeeklyPlan | None]] = []
        self.shopping_updates: list[dict[str, str]] = []
        self.fail = False

    def read_board(
        self, *, since: date | None = None, through: date | None = None
    ) -> list[BoardRow]:
        self.calls.append((since, through))
        if self.fail:
            raise NotionBoardError("private transport detail")
        return list(self.rows.values())

    def sync_plan(
        self,
        plan: WeeklyPlan,
        *,
        previous: WeeklyPlan | None = None,
        shopping: Mapping[str, str] | None = None,
    ) -> None:
        self.synced.append((plan, previous))
        self.shopping_updates.append(dict(shopping or {}))
        for meal in plan.meals:
            self.rows.setdefault(
                meal.key, BoardRow(meal.key, "opaque", meal.menu or "")
            )


class BoardRuntimeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "board.sqlite3")
        self.client = FakeBoard()
        self.model = Mock(return_value=replay_weekly_model(START))
        self.service = MealService(
            self.store,
            SAMPLE,
            self.model,
            mode="replay",
            weekly_mode=True,
            board=self.client,
            board_members=[MEMBER],
        )
        board = self.service.board
        assert board is not None
        self.board = board

    def approve_week(self) -> WeeklyPlan:
        draft_id, plan = self.service.create_weekly_draft(START)
        self.assertTrue(self.service.weekly.approve_plan(draft_id, today=START))
        return plan

    def test_poll_requests_backfill_for_unprefixed_manual_menu(self):
        plan = self.approve_week()
        self.board.poll(NOW)
        self.assertEqual(len(self.client.synced), 1)
        slot = plan.meals[0].key
        row = self.client.rows[slot]
        self.client.rows[slot] = replace(
            row, menu="수동 메뉴", menu_blocks=rich_text("수동 메뉴"), shopping=True
        )
        self.board.poll(NOW + timedelta(minutes=5))
        self.assertEqual(len(self.client.synced), 2)
        self.client.rows[slot] = replace(
            self.client.rows[slot], menu_blocks=rich_text("[아침] 수동 메뉴")
        )
        self.board.poll(NOW + timedelta(minutes=10))
        self.assertEqual(len(self.client.synced), 2)

    def test_sync_only_approved_plans_and_use_following_board_updates(self):
        draft_id, plan = self.service.create_weekly_draft(START)
        self.board.poll(NOW)
        self.assertEqual(self.client.synced, [])
        self.assertTrue(self.service.weekly.approve_plan(draft_id, today=START))
        self.board.poll(NOW + timedelta(minutes=4))
        self.assertEqual(len(self.client.calls), 1)
        self.board.poll(NOW + timedelta(minutes=5))
        self.assertEqual(len(self.client.rows), 14)
        self.assertEqual(len(self.client.synced), 1)
        self.assertEqual(
            self.client.calls[-1],
            (START - timedelta(days=28), START + timedelta(days=13)),
        )

        dinner = next(
            meal for meal in plan.meals if meal.day == START and meal.meal == "dinner"
        )
        assert dinner.proposal is not None
        row = self.client.rows[dinner.key]
        self.client.rows[dinner.key] = replace(
            row,
            owner="배우자",
            reactions={"첫째": "잘 먹음"},
            shopping=True,
            comments=(BoardComment("known-comment", "둘째는 안 먹었어", MEMBER),),
        )
        self.board.poll(NOW + timedelta(minutes=10))
        self.assertEqual(len(self.client.synced), 1)
        report = self.board.feedback(START + timedelta(days=7))
        self.assertEqual(
            report, [f"{dinner.menu} · 둘째 안 먹음", f"{dinner.menu} · 첫째 잘 먹음"]
        )
        self.assertTrue(self.board.inventory(START))
        self.assertEqual(self.board.inventory(START + timedelta(days=7)), [])
        event = MealEvent.matching(NOW.replace(hour=17, minute=30))
        assert event is not None
        self.assertFalse(self.service.scheduled(event))
        self.model.assert_called_once()
        self.assertEqual(self.store.audit()[-1]["details"]["source"], "board")
        self.assertIn("담당이 정해졌어요", self.store.audit()[-1]["details"]["reason"])
        next_start = START + timedelta(days=7)
        self.service.create_weekly_draft(
            next_start, model=replay_weekly_model(next_start)
        )
        board_read = next(
            row
            for row in self.store.audit()
            if row["event_key"] == f"{next_start}:week"
            and row["details"].get("tool") == "read_board"
        )
        self.assertEqual(board_read["details"]["result"]["feedback_count"], 2)
        self.assertNotIn("안 먹었어", str(self.store.audit()))

    def test_new_optional_columns_are_backfilled_on_an_already_synced_plan(self):
        plan = self.approve_week()
        self.board.poll(NOW)
        self.assertEqual(len(self.client.synced), 1)
        dinner = f"{START}:dinner"
        self.assertTrue(self.client.shopping_updates[0][dinner])
        self.client.rows[dinner] = replace(
            self.client.rows[dinner], recipe_link="", shopping_items=""
        )
        self.board.poll(NOW + timedelta(minutes=5))
        self.assertEqual(self.client.synced[1], (plan, plan))
        self.assertEqual(
            self.client.shopping_updates[0], self.client.shopping_updates[1]
        )

    def test_notion_shopping_publishes_only_the_filtered_draft_purchases(self):
        household = self.store.path.with_name("board-household.json")
        household.write_text(
            json.dumps(
                {
                    "preferences": [],
                    "pantry": {
                        "confirmed": ["계란"],
                        "uncertain": ["두부"],
                        "freezer": ["감자"],
                    },
                }
            ),
            encoding="utf-8",
        )
        self.service.household_path = household
        self.approve_week()
        self.board.poll(NOW)
        shown = "\n".join(self.client.shopping_updates[-1].values())
        self.assertTrue(shown.strip())
        for stocked in ("달걀", "두부", "감자", "밥"):
            self.assertNotIn(stocked, shown)
        self.assertEqual(self.client.shopping_updates[-1][f"{START}:dinner"], "")

    def test_unclassified_legacy_plan_has_no_published_shopping(self):
        self.approve_week()
        with self.store.transaction(write=True) as db:
            db.execute("UPDATE weekly_drafts SET confirm_needs = NULL")
        self.board.poll(NOW)
        self.assertEqual(len(self.client.rows), 14)
        self.assertEqual(self.client.shopping_updates[-1], {})
        dinner = f"{START}:dinner"
        self.client.rows[dinner] = replace(self.client.rows[dinner], shopping=True)
        self.board.poll(NOW + timedelta(minutes=5))
        self.assertEqual(self.board.inventory(START), [])

    def test_comments_outage_and_snapshot_survive_restart(self):
        self.approve_week()
        self.board.poll(NOW)
        evening = MealEvent.matching(NOW.replace(hour=17, minute=30))
        assert evening is not None
        self.client.rows[evening.key] = replace(
            self.client.rows[evening.key],
            comments=(
                BoardComment("handled", "내가 할게", MEMBER),
                BoardComment("ambiguous", "가상 가족 원문", MEMBER),
                BoardComment("outsider", "내가 할게", str(UUID(int=2))),
            ),
        )
        self.board.poll(NOW + timedelta(minutes=5))
        self.assertIn("담당", self.board.hold_reason(evening) or "")
        notices = self.drain(self.board)
        self.assertEqual(len(notices), 2)
        self.assertNotIn("가상 가족 원문", " ".join(notices))
        self.board.poll(NOW + timedelta(minutes=10))
        self.assertEqual(self.drain(self.board), [])
        reopened = BoardService(Store(self.store.path), self.client, [MEMBER])
        self.client.fail = True
        reopened.poll(NOW + timedelta(minutes=15))
        self.assertIn("담당", reopened.hold_reason(evening) or "")
        (outage,) = self.drain(reopened)
        self.assertIn("마지막으로 읽은", outage)
        self.assertNotIn("private transport detail", outage)
        reopened.poll(NOW + timedelta(minutes=20))
        self.assertEqual(self.drain(reopened), [])
        self.client.fail = False
        self.client.rows[evening.key] = replace(
            self.client.rows[evening.key], comments=(), status="외식"
        )
        reopened.poll(NOW + timedelta(minutes=25))
        self.assertIn("외식", reopened.hold_reason(evening) or "")
        self.client.fail = True
        reopened.poll(NOW + timedelta(minutes=30))
        self.assertEqual(len(self.drain(reopened)), 1)

    def test_outsider_alone_does_not_claim_a_meal_and_away_holds_reminder(self):
        self.approve_week()
        self.board.poll(NOW)
        tomorrow = START + timedelta(days=1)
        breakfast = MealEvent.breakfast_for(tomorrow)
        evening = MealEvent.matching(NOW.replace(hour=17, minute=30))
        assert evening is not None
        self.client.rows[evening.key] = replace(
            self.client.rows[evening.key],
            comments=(BoardComment("public-comment", "내가 할게", str(UUID(int=2))),),
        )
        self.client.rows[breakfast.key] = replace(
            self.client.rows[breakfast.key], status="외식"
        )
        self.board.poll(NOW + timedelta(minutes=5))
        self.assertTrue(self.service.scheduled(evening))
        self.assertFalse(
            self.service.queue_breakfast_reminder(
                NOW.replace(hour=7, minute=30) + timedelta(days=1)
            )
        )
        self.assertIn("외식", self.store.audit()[-1]["details"]["reason"])

    @staticmethod
    def drain(board: BoardService) -> list[str]:
        output = []
        while notice := board.take_notice():
            ident, content = notice
            output.append(content)
            board.finish_notice(ident, True)
        return output
