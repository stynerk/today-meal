import json
import unittest
from collections import Counter
from datetime import date
from pathlib import Path

FIXTURE = Path(__file__).resolve().parents[1] / "meal_alert" / "eval_cases.json"


class EvaluationFixtureTests(unittest.TestCase):
    def test_first_thirty_cover_each_required_judgment(self):
        cases = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(len(cases), 50)
        self.assertEqual(len({case["id"] for case in cases}), 50)
        self.assertEqual(
            Counter(case["kind"] for case in cases[:30]),
            {"weekly": 10, "feedback": 5, "alternate": 5, "silence": 5, "correction": 5},
        )
        self.assertTrue(all(case["expected"] for case in cases))
        self.assertTrue(
            all(date.fromisoformat(case["input"]["start"]).weekday() == 0 for case in cases)
        )
