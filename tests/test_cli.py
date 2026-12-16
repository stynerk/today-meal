import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import discord

from meal_alert.__main__ import SAMPLE, main

ENVIRONMENT = {
    "DISCORD_BOT_TOKEN": "fixture-token",
    "DISCORD_CHANNEL_ID": "123",
    "DISCORD_OWNER_ID": "456",
    "MEAL_MODEL": "openai:gpt-5-mini",
    "OPENAI_API_KEY": "fixture-model-key",
}


class CommandLineTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        old_umask = os.umask(0o077)
        self.addCleanup(os.umask, old_umask)

    def invoke(self, command: str, *options: str) -> tuple[int, str]:
        output = io.StringIO()
        argv = ["meal_alert", command, "--data-dir", str(self.data), *options]
        with patch.object(sys, "argv", argv), redirect_stdout(output):
            status = main()
        return status, output.getvalue()

    def write_household(self) -> None:
        (self.data / "household.json").write_bytes(SAMPLE.read_bytes())

    def test_eligible_replay_and_replay_state_are_separate_from_live(self) -> None:
        status, text = self.invoke("replay", "--at", "2026-12-14T17:30:00+09:00")
        self.assertEqual(status, 0, text)
        self.assertIn("이대로 할게요 / 다른 메뉴 / 오늘은 안 해요", text)
        self.assertIn("장보기 목록 항목: 1", text)

        status, history = self.invoke("history", "--replay")
        self.assertEqual(status, 0, history)
        actions = [json.loads(line)["action"] for line in history.splitlines()]
        self.assertIn("tool_called", actions)
        self.assertIn("shopping_approved", actions)

        status, shopping = self.invoke("shopping", "--replay")
        self.assertEqual(status, 0, shopping)
        self.assertEqual(json.loads(shopping)["name"], "우유")

        status, live = self.invoke("shopping")
        self.assertEqual(status, 1, live)
        self.assertFalse((self.data / "meal-alert.sqlite3").exists())

        status, duplicate = self.invoke("replay", "--at", "2026-12-14T17:30:00+09:00")
        self.assertEqual(status, 1, duplicate)
        self.assertNotIn("장보기 목록에 담을까요?", duplicate)

    def test_after_hours_replay_is_held_without_a_database(self) -> None:
        for when in (
            "2026-12-14T10:00:00+09:00",
            "2026-12-14T17:00:00+09:00",
            "2026-12-19T07:30:00+09:00",
            "2026-12-20T22:30:00+09:00",
        ):
            with self.subTest(when=when):
                status, text = self.invoke("replay", "--at", when)
                self.assertEqual(status, 1, text)
                self.assertIn("17:30 또는 22:00", text)
                self.assertFalse((self.data / "replay.sqlite3").exists())

    def test_breakfast_no_shopping_and_timezone_required(self) -> None:
        status, text = self.invoke("replay", "--at", "2026-12-14T17:30:00")
        self.assertEqual(status, 1, text)
        self.assertFalse((self.data / "replay.sqlite3").exists())

        status, text = self.invoke(
            "replay",
            "--at",
            "2026-12-14T22:00:00+09:00",
            "--scenario",
            "no-shopping",
        )
        self.assertEqual(status, 0, text)
        self.assertIn("12월 15일 [아침]", text)
        self.assertIn("약 10분", text)
        self.assertIn("내일은 안 해요", text)
        self.assertIn("오늘은 안 사도 돼요", text)
        self.assertNotIn("장보기 목록에 담을까요?", text)

    def test_friday_replay_retains_preference_for_saturday_breakfast(self) -> None:
        status, text = self.invoke(
            "replay",
            "--at",
            "2026-12-18T17:30:00+09:00",
            "--scenario",
            "correction-remember",
        )
        self.assertEqual(status, 0, text)
        self.assertIn("12월 19일 [아침] 두부 양파 덮밥과 데친 브로콜리", text)
        status, history = self.invoke("history", "--replay")
        self.assertEqual(status, 0, history)
        events = [
            row["details"]["input"]
            for line in history.splitlines()
            if (row := json.loads(line))["action"] == "event_received"
        ]
        self.assertEqual(
            [event["scheduled_at"] for event in events],
            ["2026-12-18T17:30:00+09:00", "2026-12-18T22:00:00+09:00"],
        )

    def test_weekend_proposals_use_eating_date(self) -> None:
        for when, label in (
            ("2026-12-18T22:00:00+09:00", "12월 19일 [아침]"),
            ("2026-12-19T17:30:00+09:00", "12월 19일 [저녁]"),
            ("2026-12-20T22:00:00+09:00", "12월 21일 [아침]"),
        ):
            with self.subTest(when=when):
                status, text = self.invoke(
                    "replay", "--at", when, "--scenario", "no-shopping"
                )
                self.assertEqual(status, 0, text)
                self.assertIn(label, text)

    def test_weekend_reminder_replays_all_three_answer_states(self) -> None:
        directory = self.data
        for scenario, label in (
            ("reminder-accepted", "· 리마인드**"),
            ("reminder-unanswered", "오늘은 안 해요"),
            ("reminder-skipped", "아침 리마인드 발송 0건"),
        ):
            with self.subTest(scenario=scenario):
                self.data = directory / scenario
                status, text = self.invoke(
                    "replay",
                    "--at",
                    "2026-12-19T07:30:00+09:00",
                    "--scenario",
                    scenario,
                )
                self.assertEqual(status, 0, text)
                self.assertIn(label, text)
                status, history = self.invoke("history", "--replay")
                self.assertEqual(status, 0, history)
                rows = [json.loads(line) for line in history.splitlines()]
                reminder = [
                    row
                    for row in rows
                    if row["event_key"] == "2026-12-19:breakfast-reminder"
                ]
                self.assertEqual(
                    [row["action"] for row in reminder],
                    ["breakfast_reminder_received", "held"]
                    if scenario == "reminder-skipped"
                    else [
                        "breakfast_reminder_received",
                        "delivery_started",
                        "delivered",
                    ],
                )

    def test_local_check_requires_valid_input_and_complete_settings(self) -> None:
        status, text = self.invoke("check")
        self.assertEqual(status, 1, text)
        self.assertIn("household.json", text)
        self.write_household()

        incomplete_settings = [
            {},
            {**ENVIRONMENT, "MEAL_MODEL": "unknown:example"},
            {**ENVIRONMENT, "OPENAI_API_KEY": ""},
            {**ENVIRONMENT, "DISCORD_OWNER_ID": "-1"},
        ]
        for config in incomplete_settings:
            with (
                self.subTest(settings=set(config)),
                patch.dict(os.environ, config, clear=True),
            ):
                status, text = self.invoke("check")
                self.assertEqual(status, 1, text)
                self.assertNotIn(ENVIRONMENT["DISCORD_BOT_TOKEN"], text)

        with (
            patch.dict(os.environ, ENVIRONMENT, clear=True),
            patch("meal_alert.__main__.init_chat_model") as model,
            patch("meal_alert.__main__.MealBot") as bot,
        ):
            status, text = self.invoke("check")
            self.assertEqual(status, 0, text)
            self.assertNotIn(ENVIRONMENT["OPENAI_API_KEY"], text)
            model.assert_not_called()
            bot.assert_not_called()
            self.assertFalse((self.data / "meal-alert.sqlite3").exists())

    def test_live_command_configures_the_bot_and_handles_login_failure(self) -> None:
        self.write_household()
        with (
            patch.dict(os.environ, ENVIRONMENT, clear=True),
            patch("meal_alert.__main__.init_chat_model") as model,
            patch("meal_alert.__main__.MealBot") as bot,
        ):
            status, text = self.invoke("run")
            self.assertEqual(status, 0, text)
            self.assertTrue((self.data / "meal-alert.sqlite3").exists())
            model.assert_called_once_with(
                ENVIRONMENT["MEAL_MODEL"], timeout=120, max_retries=0
            )
            self.assertEqual(bot.call_args.args[1:], (123, 456))
            self.assertTrue(bot.call_args.args[0].weekly_mode)
            bot.return_value.run.assert_called_once_with(
                ENVIRONMENT["DISCORD_BOT_TOKEN"], log_handler=None
            )

            bot.return_value.run.side_effect = discord.LoginFailure(
                ENVIRONMENT["DISCORD_BOT_TOKEN"]
            )
            status, text = self.invoke("run")
            self.assertEqual(status, 1, text)
            self.assertIn("인증에 실패", text)
            self.assertNotIn(ENVIRONMENT["DISCORD_BOT_TOKEN"], text)
