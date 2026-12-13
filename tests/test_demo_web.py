import json
import unittest

from meal_alert.demo_data import SCENARIOS, replay_record
from meal_alert.demo_web import RECORDS, ROUTES, WEB


class DemoRecordsTests(unittest.IsolatedAsyncioTestCase):
    async def test_additional_records_match_replay(self):
        for name, fixture in SCENARIOS.items():
            with self.subTest(name=name):
                record = await replay_record(name, fixture)
                saved = json.loads((WEB / f"{name}.json").read_text(encoding="utf-8"))
                self.assertEqual(record, saved)

    def test_server_serves_only_demo_assets_and_recorded_samples(self):
        self.assertEqual(ROUTES["/"][0], WEB / "index.html")
        self.assertEqual(
            {route for route in ROUTES if not route.startswith("/replays/")},
            {"/", "/demo.css", "/demo.js"},
        )
        for route, (path, _) in ROUTES.items():
            with self.subTest(route=route):
                self.assertTrue(path.is_file())
                if route.startswith("/replays/"):
                    self.assertIn(path.parent, (RECORDS, WEB))
                    record = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual(record["source"], "synthetic-replay")
                    self.assertEqual(record["discord"], "simulated")

    def test_provenance_excludes_the_replaced_menu_and_once_does_not_remember(self):
        alternate = json.loads((WEB / "alternate.json").read_text(encoding="utf-8"))
        actions = [step["action"] for step in alternate["trace"]]
        self.assertIn("alternate_requested", actions)
        reads = [
            step["details"]["result"]
            for step in alternate["trace"]
            if step["details"].get("tool") == "read_household"
        ]
        self.assertEqual(reads[0]["excluded_menus"], [])
        self.assertEqual(reads[1]["excluded_menus"], ["감자 수프"])

        once = json.loads((WEB / "correction-once.json").read_text(encoding="utf-8"))
        actions = [step["action"] for step in once["trace"]]
        self.assertIn("preference_declined", actions)
        self.assertNotIn("preference_remembered", actions)


if __name__ == "__main__":
    unittest.main()
