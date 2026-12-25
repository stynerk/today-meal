import io
import json
import os
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from langsmith import tracing_context
from langsmith import utils as smith_utils
from requests import Response, Session

from meal_alert.__main__ import main
from meal_alert.decision import decide, replay_model
from meal_alert.domain import Household, MealEvent
from meal_alert.export_traces import CASES, DEFAULT_OUTPUT, SCHEDULED_AT
from meal_alert.langsmith_replay import API_URL, WEB_URL
from meal_alert.state import Store
from meal_alert.weekly_plan import generate_weekly_plan, replay_weekly_model
from meal_alert.weekly_store import WeeklyStore

CASES_TO_SHARE = (
    "03-shopping-declined",
    "08-weekly-approved",
    "09-assigned-silence",
    "10-away-rescheduled",
    "13-weekly-button-edit",
)
PRIVATE_NAME = "실전가족이름_SENTINEL"
PRIVATE_CONTACT = "010-1234-5678"
PRIVATE_TOKEN = "private_runtime_token_sentinel"
SMITH_KEY = "ls_mock_key_sentinel"
PROJECT_ID = str(UUID(int=100))
TRACING_ENV = {
    "LANGSMITH_API_KEY": SMITH_KEY,
    "LANGSMITH_TRACING": "true",
    "LANGCHAIN_TRACING_V2": "true",
    "LANGSMITH_PROJECT": "submission-example",
    "LANGSMITH_PROJECT_ID": PROJECT_ID,
    "LANGSMITH_ENDPOINT": "https://wrong.example",
    "LANGSMITH_REVISION_ID": PRIVATE_TOKEN,
}


class LangSmithReplayTests(unittest.TestCase):
    def setUp(self):
        previous_umask = os.umask(0o077)
        self.addCleanup(os.umask, previous_umask)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.runtime_dir = self.root / "production"
        self.runtime_dir.mkdir()
        (self.runtime_dir / "household.json").write_text(
            json.dumps({"preferences": [PRIVATE_NAME, PRIVATE_CONTACT, PRIVATE_TOKEN]}),
            encoding="utf-8",
        )
        self.output_dir = self.root / "output"
        self.export_args = ["export-traces", "--output-dir", str(self.output_dir)]

    def invoke(self, *args: str) -> tuple[int, str]:
        output = io.StringIO()
        with patch("sys.argv", ["meal_alert", *args]), redirect_stdout(output):
            result = main()
        return result, output.getvalue()

    def test_default_and_operating_opt_in_make_no_langsmith_requests(self):
        env = {**TRACING_ENV, "MEAL_DATA_DIR": str(self.runtime_dir)}
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(Session, "request", autospec=True) as request,
            patch("meal_alert.langsmith_replay.Client") as client,
            patch("meal_alert.export_traces.build_report") as replay,
        ):
            result, output = self.invoke(*self.export_args, "--langsmith")
            self.assertEqual(result, 1, output)
            self.assertIn("운영 데이터 설정", output)
            self.assertFalse(self.output_dir.exists())
            replay.assert_not_called()
            client.assert_not_called()
            request.assert_not_called()
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(Session, "request", autospec=True) as request,
            patch("meal_alert.langsmith_replay.Client") as client,
        ):
            result, output = self.invoke(*self.export_args)
            self.assertEqual(result, 0, output)
            self.assertNotIn("/public/", output)
            self.assertEqual(len(list(self.output_dir.iterdir())), 2 * len(CASES))
            client.assert_not_called()
            request.assert_not_called()

    def test_shares_only_roots_after_uploading_each_real_agent_graph(self):
        requests = []
        tokens: dict[str, str] = {}

        def respond(_session, method, url, **kwargs):
            body = (
                json.loads(kwargs["data"])
                if kwargs.get("data") is not None
                else kwargs.get("json", kwargs.get("params"))
            )
            requests.append((method, url, body))
            self.assertEqual(kwargs["headers"]["x-api-key"], SMITH_KEY)
            self.assertFalse(kwargs["allow_redirects"])
            response = Response()
            response.url = url
            response.status_code = 200
            response._content_consumed = True
            if url.startswith(API_URL + "/api/v2/runs/") and method == "POST":
                token = str(UUID(int=len(tokens) + 1))
                tokens[url.split("/")[-2]] = token
                response._content = json.dumps({"share_token": token}).encode()
            elif url.startswith(API_URL + "/api/v2/runs/") and method == "GET":
                token = tokens[url.rsplit("/", 1)[-1]]
                response._content = json.dumps(
                    {"share_url": f"{WEB_URL}/public/{token}/r"}
                ).encode()
            else:
                self.assertTrue(url.startswith(API_URL + "/runs"))
                response._content = b"{}"
            return response

        env = {
            **TRACING_ENV,
            "MEAL_DATA_DIR": "",
            "DISCORD_BOT_TOKEN": PRIVATE_TOKEN,
            "LANGSMITH_RUNS_ENDPOINTS": json.dumps(
                {"https://wrong.example": PRIVATE_TOKEN}
            ),
        }
        del env[
            "LANGSMITH_ENDPOINT"
        ]  # The SDK rejects endpoint and replica env options together.
        self.output_dir.mkdir()
        # The CLI writes fresh reports without taking outbound inputs from output files.
        existing = self.output_dir / "03-shopping-declined.json"
        existing.write_text(PRIVATE_NAME + PRIVATE_CONTACT, encoding="utf-8")
        operating_db = Store(self.runtime_dir / "meal-alert.sqlite3")
        operating_db.log("private", "private", token=PRIVATE_TOKEN)
        with (
            chdir(self.runtime_dir),
            patch.dict(os.environ, env, clear=True),
            patch.object(Session, "request", autospec=True, side_effect=respond),
        ):
            result, output = self.invoke(*self.export_args, "--langsmith")
        self.assertEqual(result, 0, output)
        ingestion, sharing = requests[:-10], requests[-10:]
        self.assertTrue(
            all(url.startswith(API_URL + "/runs") for _, url, _ in ingestion)
        )
        runs = [body for method, _, body in ingestion if method == "POST"]
        updates = {
            url.rsplit("/", 1)[-1]: body
            for method, url, body in requests
            if method == "PATCH"
        }
        roots = [body for body in runs if body.get("parent_run_id") is None]
        self.assertEqual(tuple(run["name"] for run in roots), CASES_TO_SHARE)
        self.assertEqual(
            sharing,
            [
                operation
                for root in roots
                for operation in (
                    (
                        "POST",
                        f"{API_URL}/api/v2/runs/{root['id']}/share",
                        {"session_id": PROJECT_ID, "trace_id": root["id"]},
                    ),
                    (
                        "GET",
                        f"{API_URL}/api/v2/runs/{root['id']}",
                        {
                            "project_id": PROJECT_ID,
                            "start_time": root["start_time"],
                            "selects": "SHARE_URL",
                        },
                    ),
                )
            ],
        )
        self.assertEqual(
            output.splitlines()[1:],
            [f"{run['name']} {WEB_URL}/public/{tokens[run['id']]}/r" for run in roots],
        )
        for root in roots:
            self.assertEqual(root["session_name"], "submission-example")
            self.assertEqual(
                root["inputs"], {"case": root["name"], "source": "synthetic-replay"}
            )
            self.assertEqual(root["trace_id"], root["id"])
            case_runs = {
                run["id"]: run for run in runs if run["trace_id"] == root["id"]
            }
            descendants = [run for run in case_runs.values() if run["id"] != root["id"]]
            self.assertTrue(
                all(run["parent_run_id"] in case_runs for run in descendants)
            )
            self.assertTrue(
                all(
                    run["dotted_order"].startswith(root["dotted_order"] + ".")
                    for run in descendants
                )
            )
            names = {run["name"] for run in descendants}
            self.assertIn("LangGraph", names)
            self.assertIn("FilesystemMiddleware.wrap_model_call", names)
            self.assertTrue(any(run["run_type"] == "llm" for run in descendants))
            tool_name = (
                "read_household"
                if root["name"] == "03-shopping-declined"
                else "read_week_context"
            )
            tool = next(run for run in descendants if run["name"] == tool_name)
            self.assertEqual(tool["run_type"], "tool")
            tool_output = json.dumps(updates[tool["id"]]["outputs"], ensure_ascii=False)
            root_output = updates[root["id"]]["outputs"]
            self.assertTrue(root_output["summary"])
            if root["name"] == "03-shopping-declined":
                self.assertIn("inventory", tool_output)
                self.assertEqual(
                    root_output["decisions"][0]["action"], "shopping_declined"
                )
            else:
                self.assertIn("slots", tool_output)
                self.assertIn("limit_tools.wrap_model_call", names)
                self.assertIn("guard_tool.wrap_tool_call", names)
        self.assertIn("reason", updates[roots[2]["id"]]["outputs"]["decisions"][0])
        self.assertEqual(
            updates[roots[-1]["id"]]["outputs"]["result"]["approved_dinner"], "카레"
        )
        serialized = (
            json.dumps(runs + list(updates.values()), ensure_ascii=False) + output
        )
        for marker in (PRIVATE_NAME, PRIVATE_CONTACT, PRIVATE_TOKEN, SMITH_KEY):
            self.assertNotIn(marker, serialized)
        for generated in self.output_dir.iterdir():
            self.assertEqual(
                generated.read_bytes(), (DEFAULT_OUTPUT / generated.name).read_bytes()
            )

    def test_provider_error_does_not_echo_response_or_discard_local_records(self):
        attempted = []

        def respond(_session, method, url, **_kwargs):
            attempted.append(method)
            response = Response()
            response.url = url
            if method == "PATCH":
                response.status_code = 500
                response._content = f"{PRIVATE_TOKEN} {SMITH_KEY}".encode()
            else:
                response.status_code = 200
                response._content = b"{}"
            return response

        stderr = io.StringIO()
        with (
            patch.dict(os.environ, TRACING_ENV, clear=True),
            patch.object(Session, "request", autospec=True, side_effect=respond),
            redirect_stderr(stderr),
            self.assertLogs() as logs,
        ):
            result, output = self.invoke(*self.export_args, "--langsmith")
        self.assertEqual(result, 1, output)
        self.assertIn("로컬 기록", output)
        self.assertIn("PATCH", attempted)
        self.assertNotIn("PUT", attempted)
        diagnostic = output + stderr.getvalue() + "\n".join(logs.output)
        self.assertNotIn(PRIVATE_TOKEN, diagnostic)
        self.assertNotIn(SMITH_KEY, diagnostic)
        self.assertEqual(len(list(self.output_dir.iterdir())), 2 * len(CASES))

    def test_share_failure_never_falls_back_to_legacy_or_exposes_provider_body(self):
        for status in (302, 410, 200):
            with self.subTest(status=status):
                sharing = []

                def respond(
                    _session, method, url, *, status=status, sharing=sharing, **_kwargs
                ):
                    response = Response()
                    response.url = url
                    response.status_code = 200
                    response._content = b"{}"
                    response._content_consumed = True
                    if "/api/" in url or url.endswith("/share"):
                        sharing.append((method, url))
                        if method == "POST" and status == 200:
                            response._content = json.dumps(
                                {"share_token": str(UUID(int=1))}
                            ).encode()
                        else:
                            response.status_code = status
                            response._content = json.dumps(
                                {
                                    "share_url": f"https://wrong.example/{PRIVATE_TOKEN}/{SMITH_KEY}"
                                }
                            ).encode()
                    return response

                with (
                    patch.dict(os.environ, TRACING_ENV, clear=True),
                    patch.object(
                        Session, "request", autospec=True, side_effect=respond
                    ),
                ):
                    result, output = self.invoke(*self.export_args, "--langsmith")
                self.assertEqual(result, 1, output)
                self.assertIn("로컬 기록", output)
                self.assertNotIn(PRIVATE_TOKEN, output)
                self.assertNotIn(SMITH_KEY, output)
                self.assertEqual(len(list(self.output_dir.iterdir())), 2 * len(CASES))
                self.assertEqual(len(sharing), 2 if status == 200 else 1)
                method, url = sharing[0]
                self.assertEqual(method, "POST")
                self.assertTrue(url.startswith(f"{API_URL}/api/v2/runs/"))
                self.assertTrue(url.endswith("/share"))
                if status == 200:
                    self.assertEqual(sharing[1], ("GET", url.removesuffix("/share")))

    def test_invalid_project_id_preserves_local_records_without_a_request(self):
        with (
            patch.dict(
                os.environ,
                {**TRACING_ENV, "LANGSMITH_PROJECT_ID": PRIVATE_TOKEN},
                clear=True,
            ),
            patch.object(Session, "request", autospec=True) as request,
        ):
            result, output = self.invoke(*self.export_args, "--langsmith")
        self.assertEqual(result, 1, output)
        self.assertIn("LANGSMITH_PROJECT_ID", output)
        self.assertNotIn(PRIVATE_TOKEN, output)
        self.assertEqual(len(list(self.output_dir.iterdir())), 2 * len(CASES))
        request.assert_not_called()

    def test_direct_live_agents_disable_an_explicit_outer_context(self):
        start = date(2026, 12, 17)
        event = MealEvent.matching(SCHEDULED_AT)
        assert event is not None
        with (
            patch.dict(os.environ, TRACING_ENV, clear=True),
            patch.object(Session, "request", autospec=True) as request,
            tracing_context(enabled=True, parent=False),
        ):
            proposal = decide(
                replay_model(event, False, True),
                event,
                Household(preferences=[PRIVATE_NAME]),
                [],
                [],
                lambda _: None,
                lambda *_: None,
            )
            self.assertEqual(proposal.menu, "감자 수프")
            plan = generate_weekly_plan(
                replay_weekly_model(start),
                start,
                {},
                [],
                [],
                [PRIVATE_CONTACT, PRIVATE_TOKEN],
                lambda _: None,
            )
            self.assertEqual(len(plan.meals), 14)
            self.assertTrue(smith_utils.tracing_is_enabled())
            request.assert_not_called()

    def test_live_commands_ignore_ambient_tracing_and_reject_explicit_flag(self):
        start = date(2026, 12, 17)
        env = {
            **TRACING_ENV,
            "MEAL_DATA_DIR": str(self.runtime_dir),
            "MEAL_MODEL": "openai:fake",
            "OPENAI_API_KEY": PRIVATE_TOKEN,
            "DISCORD_BOT_TOKEN": PRIVATE_TOKEN,
            "DISCORD_CHANNEL_ID": "123",
            "DISCORD_OWNER_ID": "456",
        }
        data_args = ("--data-dir", str(self.runtime_dir))
        commands = (
            ("run", *data_args),
            ("weekly-plan", "--start", start.isoformat(), *data_args),
        )

        def run_bot(service, *_ids):
            self.assertEqual(service.mode, "live")
            self.assertFalse(smith_utils.tracing_is_enabled())
            # Verify this command used the actual production Fixture path.
            self.assertIn(PRIVATE_NAME, service.household().preferences)
            return unittest.mock.Mock()

        with (
            patch.dict(os.environ, env, clear=True),
            patch(
                "meal_alert.__main__.init_chat_model",
                return_value=replay_weekly_model(start),
            ),
            patch("meal_alert.__main__.MealBot", side_effect=run_bot) as bot,
            patch("langsmith.Client.create_run") as create,
            patch("meal_alert.langsmith_replay._share_root") as share,
            patch.object(Session, "request", autospec=True) as request,
        ):
            for args in commands:
                with self.subTest(command=args[0]):
                    result, output = self.invoke(*args)
                    self.assertEqual(result, 0, output)
                    with (
                        redirect_stderr(io.StringIO()),
                        self.assertRaises(SystemExit) as error,
                    ):
                        self.invoke(*args, "--langsmith")
                    self.assertEqual(error.exception.code, 2)
            bot.assert_called_once()
            create.assert_not_called()
            share.assert_not_called()
            request.assert_not_called()
        weekly = WeeklyStore(Store(self.runtime_dir / "meal-alert.sqlite3"))
        self.assertIsNotNone(weekly.pending(start))
