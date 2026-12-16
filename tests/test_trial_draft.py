import io
import json
import sqlite3
import sys
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from meal_alert.__main__ import main

DAY = "2026-12-16"
BREAKFAST = f"{DAY}:breakfast"
REMINDER = f"{DAY}:breakfast-reminder"
DINNER = f"{DAY}:dinner"


class TrialDraftTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.database = self.data / "replay.sqlite3"

    def invoke(self, *, day: str = DAY, replay: bool = True) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        argv = [
            "meal_alert",
            "trial-draft",
            "--date",
            day,
            "--data-dir",
            str(self.data),
        ]
        if replay:
            argv.append("--replay")
        with (
            patch.object(sys, "argv", argv),
            redirect_stdout(output),
            redirect_stderr(errors),
        ):
            status = main()
        return status, output.getvalue(), errors.getvalue()

    def write(self, rows: list[tuple[str, str, dict[str, object]]]) -> None:
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "CREATE TABLE trace (id INTEGER PRIMARY KEY, event_key TEXT,"
                " action TEXT, details TEXT)"
            )
            db.executemany(
                "INSERT INTO trace(event_key, action, details) VALUES (?, ?, ?)",
                [(slot, action, json.dumps(info)) for slot, action, info in rows],
            )

    def test_day_and_reminder_are_grouped_without_migrating_database(self) -> None:
        self.write(
            [
                (
                    "2026-12-15:dinner",
                    "proposal_prepared",
                    {"proposal_id": 1, "proposal": {"menu": "딴 날 국"}},
                ),
                ("2026-12-15:dinner", "delivered", {"proposal_id": 1, "kind": "menu"}),
                (
                    BREAKFAST,
                    "event_received",
                    {"input": {"scheduled_at": "2026-12-15T22:00:00+09:00"}},
                ),
                (
                    BREAKFAST,
                    "proposal_prepared",
                    {"proposal_id": 2, "proposal": {"menu": "아이용 짜장밥"}},
                ),
                (BREAKFAST, "delivered", {"proposal_id": 2, "kind": "menu"}),
                (
                    REMINDER,
                    "delivered",
                    {"proposal_id": 2, "kind": "breakfast_reminder"},
                ),
                (BREAKFAST, "menu_accepted", {"proposal_id": 2}),
                (
                    DINNER,
                    "proposal_prepared",
                    {"proposal_id": 3, "proposal": {"menu": "감자 수프"}},
                ),
                (DINNER, "delivered", {"proposal_id": 3, "kind": "menu"}),
                (DINNER, "menu_accepted", {"proposal_id": 3}),
                (DINNER, "delivered", {"proposal_id": 3, "kind": "shopping"}),
                (
                    DINNER,
                    "shopping_approved",
                    {"proposal_id": 3, "items": ["비공개 재료"]},
                ),
            ]
        )
        before = self.database.read_bytes()
        status, report, errors = self.invoke()
        self.assertEqual((status, errors), (0, ""))
        self.assertEqual(
            report.splitlines(),
            [
                "| 끼니 | 비서의 판단 | 사용자 반응 | 배운 것 |",
                "|---|---|---|---|",
                "| 아침 | 제안: 아이용 짜장밥 · 아침 리마인드 발송 | 채택 | |",
                "| 저녁 | 제안: 감자 수프 · 장보기: 승인 | 채택 | |",
            ],
        )
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(self.invoke(replay=False), (0, "기록 없음\n", ""))
        self.assertFalse((self.data / "meal-alert.sqlite3").exists())

    def test_changes_silence_and_skips_have_fixed_outcomes(self) -> None:
        self.write(
            [
                (
                    BREAKFAST,
                    "proposal_prepared",
                    {"proposal_id": 1, "proposal": {"menu": "배와 오트밀"}},
                ),
                (BREAKFAST, "delivered", {"proposal_id": 1, "kind": "menu"}),
                (BREAKFAST, "text_reply_received", {"reply": "비공개 답장이에요"}),
                (
                    BREAKFAST,
                    "proposal_prepared",
                    {"proposal_id": 2, "proposal": {"menu": "감자수프"}},
                ),
                (BREAKFAST, "delivered", {"proposal_id": 2, "kind": "menu"}),
                (BREAKFAST, "menu_accepted", {"proposal_id": 2}),
                (
                    BREAKFAST,
                    "shopping_declined",
                    {"proposal_id": 2, "reason": "비공개"},
                ),
                (
                    f"{DAY}:lunch",
                    "held",
                    {
                        "source": "confirmed_recurring_meal",
                        "reason": "비공개 일정이에요",
                    },
                ),
                (
                    DINNER,
                    "proposal_prepared",
                    {"proposal_id": 3, "proposal": {"menu": "고구마전"}},
                ),
                (DINNER, "delivered", {"proposal_id": 3, "kind": "menu"}),
                (DINNER, "held", {"proposal_id": 3, "reason": "오늘은 안 해요"}),
            ]
        )
        status, report, errors = self.invoke()
        self.assertEqual((status, errors), (0, ""))
        self.assertIn(
            "| 아침 | 제안: 배와 오트밀 · 수정 제안: 감자수프 · 장보기: 거절 | 수정 후 채택 | |",
            report,
        )
        self.assertIn("| 점심 | 침묵(반복 일정) | — | |", report)
        self.assertIn("| 저녁 | 제안: 고구마전 | 건너뜀 | |", report)
        self.assertNotIn("비공개", report)

    def test_prepared_but_unsent_menu_is_not_reported_as_a_proposal(self) -> None:
        self.write(
            [
                (
                    BREAKFAST,
                    "proposal_prepared",
                    {"proposal_id": 1, "proposal": {"menu": "미발송 메뉴"}},
                ),
                (BREAKFAST, "held", {"kind": "menu", "reason": "미발송 원문"}),
                (
                    REMINDER,
                    "held",
                    {
                        "kind": "breakfast_reminder",
                        "reason": "전날 22:00에 보낸 아침 제안이 없어요.",
                    },
                ),
            ]
        )
        status, report, errors = self.invoke()
        self.assertEqual((status, errors), (0, ""))
        self.assertIn(
            "| 아침 | 보류(제안 미발송) · 리마인드 미발송(전날 제안 없음) | — | |",
            report,
        )
        self.assertNotIn("미발송 메뉴", report)
        self.assertNotIn("미발송 원문", report)

    def test_menu_names_and_only_safe_fields_are_rendered(self) -> None:
        identity = "1" * 18
        hidden = "비공개 이름 가나 가족 일정"
        recipient = "internal" + "@" + "example.test"
        alias = f"{chr(72)}{chr(74)}의 짜장밥"
        secret = "비공개 조리 이유"
        safe_menu = "감자\u200b수프|\r\n아이용 **간단** 요리"
        long = "아주긴요리" * 10
        menus = [
            hidden,
            identity,
            recipient,
            alias,
            "https://example.test/a",
            safe_menu,
            long,
        ]
        self.write(
            [
                ("household", "household_change_proposed", {"input": hidden}),
                (
                    DINNER,
                    "tool_called",
                    {
                        "tool": "read_household",
                        "result": {
                            "preferences": ["읽은 환경 비공개"],
                            "channel_id": identity,
                        },
                    },
                ),
                *(
                    (DINNER, step, {"proposal_id": i, **details})
                    for i, name in enumerate(menus, 1)
                    for step, details in (
                        (
                            "proposal_prepared",
                            {
                                "proposal": {
                                    "menu": name,
                                    "reason": secret,
                                    "message_id": identity,
                                }
                            },
                        ),
                        ("delivered", {"kind": "menu", "message_id": identity}),
                    )
                ),
            ]
        )
        status, report, errors = self.invoke()
        self.assertEqual((status, errors), (0, ""))
        self.assertEqual(report.count("메뉴 이름 가림"), 5)
        self.assertEqual(len(report.splitlines()), 3)
        self.assertEqual(report.splitlines()[-1].count("|"), 5)
        self.assertIn("감자수프 아이용 간단 요리", report)
        self.assertIn(long[:40], report)
        self.assertNotIn(long[:41], report)
        self.assertNotIn("\u200b", report)
        for value in (identity, recipient, hidden, alias, secret, "읽은 환경 비공개"):
            self.assertNotIn(value, report)

    def test_empty_date_and_malformed_database_have_no_raw_output(self) -> None:
        self.assertEqual(self.invoke(), (0, "기록 없음\n", ""))
        self.assertFalse(self.database.exists())
        self.write([(DINNER, "held", {"reason": "비공개 사유"})])
        self.assertEqual(self.invoke(day="2026-12-17"), (0, "기록 없음\n", ""))
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "UPDATE trace SET details = ?", ("비공개 원문이 든 잘못된 JSON",)
            )
        self.assertEqual(self.invoke(), (1, "판단 기록을 읽지 못했습니다.\n", ""))
        self.database.write_bytes(b"not a database")
        self.assertEqual(self.invoke(), (1, "판단 기록을 읽지 못했습니다.\n", ""))

    def test_invalid_date_does_not_echo_input(self) -> None:
        self.assertEqual(
            self.invoke(day="비공개 날짜"),
            (1, "날짜를 YYYY-MM-DD 형식으로 입력하세요.\n", ""),
        )
