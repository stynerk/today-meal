import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from meal_alert.__main__ import main
from meal_alert.state import Store


class BoardReplayTests(unittest.TestCase):
    def test_replay_records_two_silence_decisions_and_next_week_board_read(self):
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            with (
                patch.dict("os.environ", {}, clear=True),
                patch(
                    "sys.argv", ["meal_alert", "board-replay", "--data-dir", directory]
                ),
                redirect_stdout(output),
            ):
                self.assertEqual(main(), 0, output.getvalue())
            self.assertIn("14끼니", output.getvalue())
            self.assertNotIn("그건 다시", output.getvalue())
            rows = Store(Path(directory) / "replay.sqlite3").audit()
            self.assertEqual(
                {
                    row["event_key"]
                    for row in rows
                    if row["details"].get("source") == "board"
                },
                {"2026-12-21:dinner", "2026-12-22:dinner"},
            )
            self.assertTrue(
                any(
                    row["event_key"] == "2026-12-28:week"
                    and row["details"].get("tool") == "read_board"
                    for row in rows
                )
            )
            self.assertEqual(
                sum(row["action"] == "board_unavailable" for row in rows), 1
            )
