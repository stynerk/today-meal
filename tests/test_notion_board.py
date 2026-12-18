import copy
import unittest
from datetime import date
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from meal_alert.notion_board import NotionBoard, NotionBoardError, plain_text, rich_text
from meal_alert.recipe_links import recipe_url
from meal_alert.weekly_plan import generate_weekly_plan, replay_weekly_model

START = date(2026, 12, 17)
SOURCE = str(UUID(int=1))
SLOT = "2026-12-17:dinner"


class FakeNotion:
    def __init__(self):
        self.rows = []
        self.comments = {}
        self.writes = []
        self.calls = []
        self.lose_first_write_response = False
        self.fail_read = False
        self.fail_schema_read = False
        self.schema = {}

    def __call__(self, method, path, body):
        self.calls.append((method, path, copy.deepcopy(body)))
        if method == "GET" and path == f"/data_sources/{SOURCE}":
            if self.fail_schema_read:
                raise TimeoutError("private response from upstream")
            return {"properties": self.schema}
        if method == "POST" and path == f"/data_sources/{SOURCE}/query":
            if self.fail_read:
                raise TimeoutError("private response from upstream")
            assert body is not None
            offset = int(body.get("start_cursor", 0))
            rows = self.rows[offset : offset + 5]
            cursor = str(offset + 5) if len(self.rows) > offset + 5 else None
            return self.page(rows, cursor)
        if method == "GET" and path.startswith("/comments?"):
            params = parse_qs(urlsplit(path).query)
            comments = self.comments.get(params["block_id"][0], [])
            offset = int(params.get("start_cursor", [0])[0])
            reply = comments[offset : offset + 1]
            cursor = str(offset + 1) if len(comments) > offset + 1 else None
            return self.page(reply, cursor)
        if (method, path) == ("POST", "/pages"):
            assert body is not None
            self.writes.append((method, path, copy.deepcopy(body)))
            assert body["parent"] == {
                "type": "data_source_id",
                "data_source_id": SOURCE,
            }
            row = {
                "id": str(UUID(int=10 + len(self.rows))),
                "properties": body["properties"],
            }
            self.rows.append(copy.deepcopy(row))
            if self.lose_first_write_response:
                self.lose_first_write_response = False
                raise TimeoutError("private response from upstream")
            return row
        if method == "PATCH" and path.startswith("/pages/"):
            assert body is not None
            self.writes.append((method, path, copy.deepcopy(body)))
            row = next(row for row in self.rows if path.endswith(row["id"]))
            row["properties"].update(copy.deepcopy(body["properties"]))
            return row
        raise AssertionError("unexpected mock request")

    @staticmethod
    def page(items, cursor):
        return {
            "object": "list",
            "results": copy.deepcopy(items),
            "next_cursor": cursor,
            "has_more": cursor is not None,
        }


def week(fixed=None):
    return generate_weekly_plan(
        replay_weekly_model(START), START, fixed or {}, [], [], [], lambda _: None
    )


def modify(plan, slot, **updates):
    meals = [
        meal.model_copy(update=updates) if meal.key == slot else meal
        for meal in plan.meals
    ]
    return plan.model_copy(update={"meals": meals})


class NotionBoardTests(unittest.TestCase):
    def setUp(self):
        self.transport = FakeNotion()
        self.board = NotionBoard("", SOURCE, transport=self.transport)

    def test_create_and_read_reviewed_properties_and_paginated_comments(self):
        self.board.sync_plan(week({SLOT: "유부초밥"}))
        self.assertEqual(len(self.transport.rows), 14)
        row = self.transport.rows[1]
        properties = row["properties"]
        self.assertEqual(plain_text(properties["메뉴"]["title"]), "[저녁] 유부초밥")
        self.assertTrue(
            plain_text(
                self.transport.rows[0]["properties"]["메뉴"]["title"]
            ).startswith("[아침] ")
        )
        self.assertEqual(
            set(properties),
            {
                "메뉴",
                "날짜",
                "끼니",
                "조리 시간",
                "조리 순서",
                "상태",
                "담당",
                "첫째 반응",
                "둘째 반응",
                "장보기",
            },
        )
        properties.update(
            {
                "담당": {"select": {"name": "배우자"}},
                "첫째 반응": {"select": {"name": "잘 먹음"}},
                "장보기": {"checkbox": True},
            }
        )
        self.transport.comments[row["id"]] = [
            {
                "id": str(UUID(int=90 + index)),
                "rich_text": rich_text(text),
                "created_by": {"id": str(UUID(int=99))},
            }
            for index, text in enumerate(("내가 할게", "둘째는 안 먹었어"))
        ]
        rows = self.board.read_board()
        self.assertEqual(len(rows), 14)
        observed = next(item for item in rows if item.key == SLOT)
        self.assertEqual((observed.menu, observed.status), ("유부초밥", "확정"))
        self.assertEqual(observed.owner, "배우자")
        self.assertEqual(observed.reactions, {"첫째": "잘 먹음"})
        self.assertTrue(observed.shopping)
        self.assertEqual(
            [comment.text for comment in observed.comments],
            ["내가 할게", "둘째는 안 먹었어"],
        )
        self.assertEqual(observed.comments[0].author_id, str(UUID(int=99)))

    def test_each_retry_reads_slot_keys_again_after_ambiguous_create(self):
        plan = week()
        self.transport.lose_first_write_response = True
        with self.assertRaisesRegex(NotionBoardError, "^노션 보드 요청에 실패했어요.$"):
            self.board.sync_plan(plan)
        self.assertEqual(len(self.transport.rows), 1)
        self.board.sync_plan(plan)
        self.board.sync_plan(plan)
        self.assertEqual(len(self.transport.writes), 14)
        self.assertEqual(len(self.transport.rows), 14)

    def test_optional_columns_are_written_for_creates_and_replans(self):
        self.transport.schema = {
            "레시피": {"type": "url"},
            "살 재료": {"type": "rich_text"},
        }
        original = week()
        self.board.sync_plan(original, shopping={SLOT: "두부 1모, 쌀 양 확인 필요"})
        properties = self.transport.rows[1]["properties"]
        self.assertEqual(properties["레시피"]["url"], recipe_url("두부 밥"))
        self.assertEqual(
            properties["살 재료"], {"rich_text": rich_text("두부 1모, 쌀 양 확인 필요")}
        )
        changed = week({SLOT: "유부초밥"})
        self.board.sync_plan(changed, previous=original)
        updated = self.transport.writes[-1][2]["properties"]
        self.assertEqual(updated["레시피"], {"url": recipe_url("유부초밥")})
        self.assertEqual(updated["살 재료"], {"rich_text": []})

    def test_alternate_updates_target_even_after_previous_shopping_was_checked(self):
        self.transport.schema = {"살 재료": {"type": "rich_text"}}
        original = week()
        self.board.sync_plan(original, shopping={SLOT: "두부 1모"})
        row = self.transport.rows[1]
        row["properties"]["장보기"] = {"checkbox": True}
        self.transport.writes.clear()
        target = original.meal_for(START, "dinner")
        assert target is not None and target.proposal is not None
        changed = modify(
            original,
            SLOT,
            proposal=target.proposal.model_copy(update={"menu": "달걀 수프"}),
        )
        self.board.sync_plan(
            changed,
            previous=original,
            shopping={SLOT: "달걀 두 알"},
            alternates=frozenset({SLOT}),
        )
        self.assertEqual(len(self.transport.writes), 1)
        method, path, body = self.transport.writes[0]
        self.assertEqual((method, path), ("PATCH", f"/pages/{row['id']}"))
        self.assertEqual(
            plain_text(body["properties"]["메뉴"]["title"]), "[저녁] 달걀 수프"
        )
        self.assertEqual(
            body["properties"]["살 재료"], {"rich_text": rich_text("달걀 두 알")}
        )
        self.assertEqual(body["properties"]["장보기"], {"checkbox": False})
        self.board.sync_plan(
            changed,
            previous=original,
            shopping={SLOT: "달걀 두 알"},
            alternates=frozenset({SLOT}),
        )
        self.assertEqual(len(self.transport.writes), 1)

    def test_missing_wrong_type_or_unavailable_schema_keeps_core_writes(self):
        self.transport.schema = {"레시피": {"type": "rich_text"}}
        self.board.sync_plan(week())
        self.assertEqual(len(self.transport.writes), 14)
        for _, _, body in self.transport.writes:
            self.assertNotIn("레시피", body["properties"])
            self.assertNotIn("살 재료", body["properties"])
        other = FakeNotion()
        other.fail_schema_read = True
        board = NotionBoard("", SOURCE, transport=other)
        board.sync_plan(week())
        self.assertEqual(len(other.writes), 14)

    def test_backfill_only_empty_optional_fields_for_unchanged_plan(self):
        plan = week()
        self.board.sync_plan(plan)
        self.transport.schema = {
            "레시피": {"type": "url"},
            "살 재료": {"type": "rich_text"},
        }
        properties = self.transport.rows[1]["properties"]
        properties.update(
            {
                "레시피": {"url": "https://example.org/recipe"},
                "살 재료": {"rich_text": []},
            }
        )
        self.board.sync_plan(plan, previous=plan, shopping={SLOT: "두부 1모"})
        _, _, patched = self.transport.writes[-1]
        self.assertEqual(
            patched["properties"], {"살 재료": {"rich_text": rich_text("두부 1모")}}
        )
        self.assertEqual(properties["레시피"], {"url": "https://example.org/recipe"})
        self.board.sync_plan(plan, previous=plan, shopping={SLOT: "두부 1모"})
        self.assertEqual(len(self.transport.writes), 15)

    def test_replan_patches_own_fields_and_preserves_human_feedback(self):
        original = week()
        self.board.sync_plan(original)
        row = self.transport.rows[1]
        properties = row["properties"]
        properties["담당"] = {"select": {"name": "배우자"}}
        properties["둘째 반응"] = {"select": {"name": "안 먹음"}}
        changed = week({SLOT: "유부초밥"})
        self.board.sync_plan(changed, previous=original)
        self.board.sync_plan(changed, previous=original)
        self.assertEqual(len(self.transport.writes), 15)
        scope = self.transport.writes[-1][2]["properties"]
        self.assertEqual(set(scope), {"메뉴", "상태", "조리 시간", "조리 순서"})
        self.assertEqual(plain_text(scope["메뉴"]["title"]), "[저녁] 유부초밥")
        current = next(item for item in self.board.read_board() if item.key == SLOT)
        self.assertEqual((current.menu, current.owner), ("유부초밥", "배우자"))
        self.assertEqual(current.reactions, {"둘째": "안 먹음"})

    def test_legacy_and_unmatched_manual_titles_get_only_one_correct_prefix(self):
        plan = week()
        self.board.sync_plan(plan)
        first, second = (row["properties"] for row in self.transport.rows[:2])
        first["메뉴"] = {"title": rich_text("달걀 토스트")}
        second["메뉴"] = {
            "title": [
                *rich_text("[아침] [저"),
                {
                    "type": "text",
                    "text": {
                        "content": "녁] 수동 메뉴",
                        "link": {"url": "https://example.org"},
                    },
                    "annotations": {"bold": True},
                },
            ]
        }
        second["장보기"] = {"checkbox": True}
        second["상태"] = {"select": {"name": "외식"}}

        self.assertEqual(
            [row.menu for row in self.board.read_board()[:2]],
            ["달걀 토스트", "수동 메뉴"],
        )
        self.board.sync_plan(plan, previous=plan)
        self.board.sync_plan(plan, previous=plan)

        self.assertEqual(len(self.transport.writes), 16)
        self.assertEqual(plain_text(first["메뉴"]["title"]), "[아침] 달걀 토스트")
        self.assertEqual(plain_text(second["메뉴"]["title"]), "[저녁] 수동 메뉴")
        self.assertEqual(
            second["메뉴"]["title"][1]["text"]["link"], {"url": "https://example.org"}
        )
        self.assertEqual(second["메뉴"]["title"][1]["annotations"], {"bold": True})
        self.assertEqual(second["장보기"], {"checkbox": True})
        self.assertEqual(second["상태"], {"select": {"name": "외식"}})
        self.assertTrue(
            all(
                set(body["properties"]) == {"메뉴"}
                for _, _, body in self.transport.writes[-2:]
            )
        )

    def test_seeded_manually_edited_and_checked_rows_keep_recipe(self):
        original = week()
        self.board.sync_plan(original)
        row = self.transport.rows[1]
        props = row["properties"]
        self.board.sync_plan(week({SLOT: "유부초밥"}))
        self.assertEqual(len(self.transport.writes), 14)
        props["장보기"] = {"checkbox": True}
        self.board.sync_plan(week({SLOT: "유부초밥"}), previous=original)
        self.assertEqual(len(self.transport.writes), 14)
        props["장보기"] = {"checkbox": False}
        props["조리 순서"] = {"rich_text": rich_text("팬에 한 번 더 익혀요.")}
        self.board.sync_plan(week({SLOT: "유부초밥"}), previous=original)
        self.assertEqual(len(self.transport.writes), 14)

    def test_public_projection_refuses_sensitive_batch_before_any_write(self):
        for bad_menu in (
            "아이 이름: 가상민",
            "학교 앞 https://example.org",
            "가상민의 오트밀",
        ):
            with self.subTest():
                board = NotionBoard(
                    "", SOURCE, transport=self.transport, private_terms=("가상민",)
                )
                with self.assertRaises(NotionBoardError):
                    board.sync_plan(week({SLOT: bad_menu}))
                self.assertEqual(self.transport.calls, [])

    def test_duplicate_slots_fail_before_any_write(self):
        plan = week()
        self.board.sync_plan(plan)
        self.transport.rows.append(copy.deepcopy(self.transport.rows[0]))
        with self.assertRaisesRegex(NotionBoardError, "두 줄"):
            self.board.sync_plan(plan)
        self.assertEqual(len(self.transport.writes), 14)

    def test_hold_reason_is_not_published_or_inferred_to_mean_eating_out(self):
        source = week()
        private = "내부에서만 기록한 일정 확인 문장"
        plan = modify(source, SLOT, proposal=None, skip_reason=private)
        self.board.sync_plan(plan)
        row = next(item for item in self.board.read_board() if item.key == SLOT)
        self.assertEqual((row.menu, row.status), ("이미 정한 끼니", "확정"))
        self.assertNotIn(private, repr(self.transport.writes))

    def test_failed_reads_hide_provider_details(self):
        self.transport.fail_read = True
        with self.assertRaisesRegex(NotionBoardError, "^노션 보드 요청에 실패했어요.$"):
            self.board.read_board()
