import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from meal_alert.__main__ import main
from meal_alert.eval_runner import MODEL_CASES, load_cases, run_evaluation


class MealEvalRunnerTests(unittest.TestCase):
    def test_mock_cli_has_complete_minimum_with_predeclared_expectations(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.dict(os.environ, {}, clear=True),
            patch("meal_alert.__main__.init_chat_model") as model,
            patch(
                "sys.argv",
                ["meal_alert", "eval", "--limit", "30", "--output-dir", temp],
            ),
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(main(), 0)
            model.assert_not_called()
            output = Path(temp)
            report = json.loads((output / "mock.json").read_text(encoding="utf-8"))
            self.assertEqual(
                [report[key] for key in ("selected", "finished", "passed", "failed")],
                [30, 30, 30, 0],
            )
            self.assertEqual(
                [row["id"] for row in report["results"]], report["selected_ids"]
            )
            self.assertEqual(
                [row["expected"] for row in report["results"]],
                [case.expected for case in load_cases()[:30]],
            )
            self.assertIn(
                "실제 모델 통과율의 근거로 쓰지", (output / "mock.md").read_text()
            )
            self.assertFalse((output / "live.json").exists())

    def test_runtime_settings_block_cli_before_model_or_output(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.dict(os.environ, {"MEAL_DATA_DIR": "/fake/operation"}, clear=True),
            patch("meal_alert.__main__.init_chat_model") as model,
            patch(
                "sys.argv",
                [
                    "meal_alert",
                    "eval",
                    "--live-model",
                    "--limit",
                    "30",
                    "--output-dir",
                    temp,
                ],
            ),
            redirect_stdout(StringIO()) as stdout,
        ):
            self.assertEqual(main(), 1)
            self.assertIn("운영 데이터 경로", stdout.getvalue())
            self.assertFalse(list(Path(temp).iterdir()))
            model.assert_not_called()

    def test_live_mock_transport_checkpoints_failed_cases_without_raw_errors(self):
        secret = "synthetic-provider-error-sentinel"

        def simulate(case, _directory, model_factory):
            if case.id == "weekly-01":
                raise RuntimeError(secret)
            if case.kind in MODEL_CASES:
                model_factory()
            return {"검증": True}, int(case.kind in MODEL_CASES)

        with (
            tempfile.TemporaryDirectory() as temp,
            patch.dict(os.environ, {}, clear=True),
            patch("meal_alert.eval_runner.exercise", side_effect=simulate),
            patch("meal_alert.eval_runner._write_summary") as checkpoints,
            redirect_stdout(StringIO()) as stdout,
        ):
            status = run_evaluation(
                Path(temp),
                limit=30,
                live_factory=lambda: unittest.mock.Mock(),
                model_name="anthropic:claude-test",
            )
            self.assertEqual(status, 1)
            reports = [call.args[1] for call in checkpoints.call_args_list]
            self.assertEqual(
                [report["finished"] for report in reports], list(range(31))
            )
            result = reports[-1]
            self.assertEqual([result["passed"], result["failed"]], [29, 1])
            self.assertEqual(result["results"][0]["id"], "weekly-01")
            self.assertEqual(
                result["results"][0]["failures"], ["사례 처리 실패 (RuntimeError)"]
            )
            self.assertNotIn(secret, json.dumps(result) + stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
