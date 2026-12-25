import io
import json
import os
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from requests import Response, Session

from meal_alert.__main__ import main
from meal_alert.langsmith_replay import (
    API_URL,
    LIVE_MODEL_CASES,
    LIVE_MODEL_SUFFIX,
    WEB_URL,
)
from meal_alert.replay_weekly_traces import START
from meal_alert.weekly_plan import _replay_draft, replay_weekly_model

MODEL = "anthropic:claude-sonnet-4-6"
SENTINEL = "PRIVATE_OPERATING_SENTINEL"
PROJECT_ID = str(UUID(int=100))
ENV = {
    "MEAL_MODEL": MODEL,
    "ANTHROPIC_API_KEY": "synthetic-claude-key",
    "LANGSMITH_API_KEY": "synthetic-langsmith-key",
    "LANGSMITH_PROJECT_ID": PROJECT_ID,
    "LANGSMITH_TRACING": "true",
    "DISCORD_BOT_TOKEN": SENTINEL,
}
ARGS = ("export-traces", "--langsmith", "--live-model")
HAS_ANTHROPIC = find_spec("langchain_anthropic") is not None
CLAUDE_REQUIRED = "Claude 선택 의존성 미설치"


class LiveModelSubmissionTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.private = self.folder / "household.json"
        self.private.write_text(
            json.dumps({"preferences": [SENTINEL]}), encoding="utf-8"
        )
        self.requests = []
        self.tokens = {}

    def invoke(self, *args):
        buffer = io.StringIO()
        with patch("sys.argv", ["meal_alert", *args]), redirect_stdout(buffer):
            return main(), buffer.getvalue()

    def respond(self, _session, method, url, **kwargs):
        body = (
            json.loads(kwargs["data"])
            if kwargs.get("data") is not None
            else kwargs.get("json", kwargs.get("params"))
        )
        self.requests.append((method, url, body))
        response = Response()
        response.url, response.status_code = url, 200
        response._content_consumed = True
        if url.startswith(API_URL + "/api/v2/runs/") and method == "POST":
            run_id = url.split("/")[-2]
            self.assertEqual(body, {"session_id": PROJECT_ID, "trace_id": run_id})
            token = str(UUID(int=len(self.requests)))
            self.tokens[run_id] = token
            response._content = json.dumps({"share_token": token}).encode()
        elif url.startswith(API_URL + "/api/v2/runs/") and method == "GET":
            self.assertEqual(body["project_id"], PROJECT_ID)
            self.assertEqual(body["selects"], "SHARE_URL")
            token = self.tokens[url.rsplit("/", 1)[-1]]
            response._content = json.dumps(
                {"share_url": f"{WEB_URL}/public/{token}/r"}
            ).encode()
        else:
            self.assertTrue(url.startswith(API_URL + "/runs"))
            response._content = b"{}"
        return response

    def validated_roots(self):
        posts = [
            body
            for method, url, body in self.requests
            if method == "POST" and url == API_URL + "/runs"
        ]
        roots = [body for body in posts if not body.get("parent_run_id")]
        updates = {
            url.rsplit("/", 1)[-1]: body
            for method, url, body in self.requests
            if method == "PATCH"
        }
        shares = set(self.tokens)
        for root in roots:
            if root["id"] not in shares:
                continue
            nodes = [run for run in posts if run.get("trace_id") == root["id"]]
            self.assertTrue(any(run["run_type"] == "llm" for run in nodes))
            self.assertTrue(any(run["name"] == "read_week_context" for run in nodes))
            self.assertEqual(
                updates[root["id"]]["outputs"]["validation"],
                {
                    "fourteen_meals": True,
                    "weekday_breakfast_ten_minutes": True,
                    "all_breakfast_backups": True,
                    "read_week_context": True,
                },
            )
        return [root["name"] for root in roots if root["id"] in shares]

    def test_production_data_blocks_both_clients_before_any_request(self):
        with (
            patch.dict(
                os.environ, {**ENV, "MEAL_DATA_DIR": str(self.folder)}, clear=True
            ),
            patch("meal_alert.__main__.init_chat_model") as model,
            patch("meal_alert.langsmith_replay.Client") as langsmith,
            patch.object(Session, "request", autospec=True) as request,
        ):
            code, output = self.invoke(*ARGS)
        self.assertEqual(code, 1)
        self.assertIn("운영 데이터", output)
        model.assert_not_called()
        langsmith.assert_not_called()
        request.assert_not_called()

    @unittest.skipUnless(HAS_ANTHROPIC, CLAUDE_REQUIRED)
    def test_uses_anthropic_settings_and_shares_both_validated_workflows(self):
        with (
            chdir(self.folder),
            patch.dict(os.environ, ENV, clear=True),
            patch(
                "meal_alert.__main__.init_chat_model",
                return_value=replay_weekly_model(START),
            ) as init_model,
            patch.object(Session, "request", autospec=True, side_effect=self.respond),
        ):
            code, output = self.invoke(*ARGS)
        self.assertEqual(code, 0, output)
        self.assertEqual(init_model.call_args.args, (MODEL,))
        self.assertEqual(
            init_model.call_args.kwargs["base_url"], "https://api.anthropic.com"
        )
        self.assertEqual(
            self.validated_roots(),
            [slug + LIVE_MODEL_SUFFIX for slug in LIVE_MODEL_CASES],
        )
        self.assertIn("14끼니", output)
        self.assertIn("외식 재배치·알림 보류", output)
        self.assertEqual(output.count("https://smith.langchain.com/public/"), 2)
        self.assertNotIn(SENTINEL, json.dumps(self.requests) + output)
        self.assertEqual(list(self.folder.iterdir()), [self.private])

    @unittest.skipUnless(HAS_ANTHROPIC, CLAUDE_REQUIRED)
    def test_one_case_option_does_not_run_the_other_case(self):
        with (
            patch.dict(os.environ, ENV, clear=True),
            patch(
                "meal_alert.__main__.init_chat_model",
                return_value=replay_weekly_model(START),
            ),
            patch.object(Session, "request", autospec=True, side_effect=self.respond),
        ):
            code, output = self.invoke(*ARGS, "--live-case", LIVE_MODEL_CASES[0])
        self.assertEqual(code, 0, output)
        self.assertEqual(
            self.validated_roots(), [LIVE_MODEL_CASES[0] + LIVE_MODEL_SUFFIX]
        )
        self.assertNotIn(LIVE_MODEL_CASES[1], output)

    @unittest.skipUnless(HAS_ANTHROPIC, CLAUDE_REQUIRED)
    def test_invalid_second_case_cannot_be_shared_and_preserves_first_link(self):
        model = replay_weekly_model(START)
        original = type(model)._generate
        attempts = 0

        def second_case_failure(instance, *args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts > 2:
                raise RuntimeError(SENTINEL)
            return original(instance, *args, **kwargs)

        with (
            patch.dict(os.environ, ENV, clear=True),
            patch("meal_alert.__main__.init_chat_model", return_value=model),
            patch.object(type(model), "_generate", new=second_case_failure),
            patch.object(Session, "request", autospec=True, side_effect=self.respond),
        ):
            code, output = self.invoke(*ARGS)
        self.assertEqual(code, 1, output)
        self.assertEqual(
            self.validated_roots(), [LIVE_MODEL_CASES[0] + LIVE_MODEL_SUFFIX]
        )
        self.assertIn(f"{LIVE_MODEL_CASES[1]} 실제 모델 또는 앱 검증 실패", output)
        self.assertEqual(output.count("https://smith.langchain.com/public/"), 1)
        self.assertNotIn(SENTINEL, json.dumps(self.requests) + output)

    @unittest.skipUnless(HAS_ANTHROPIC, CLAUDE_REQUIRED)
    def test_real_anthropic_adapter_with_in_process_http(self):
        import httpx
        from anthropic import DefaultHttpxClient

        if not issubclass(DefaultHttpxClient, httpx.Client):
            import httpx2 as httpx

        claude_requests = []
        draft = _replay_draft(START).model_dump(mode="json")

        def respond(request):
            self.assertEqual(str(request.url), "https://api.anthropic.com/v1/messages")
            payload = json.loads(request.content)
            claude_requests.append(payload)
            call = len(claude_requests)
            read = call % 2 == 1
            return httpx.Response(
                200,
                json={
                    "id": f"msg_mock_{call}",
                    "type": "message",
                    "role": "assistant",
                    "model": payload["model"],
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"toolu_mock_{call}",
                            "name": "read_week_context" if read else "WeeklyDraft",
                            "input": {} if read else draft,
                        }
                    ],
                    "stop_reason": "tool_use",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 8, "output_tokens": 8},
                },
            )

        class MockClaudeClient(DefaultHttpxClient):
            def __init__(self, *args, **kwargs):
                super().__init__(
                    *args, transport=httpx.MockTransport(respond), **kwargs
                )

        with (
            chdir(self.folder),
            patch.dict(os.environ, ENV, clear=True),
            patch("anthropic.DefaultHttpxClient", MockClaudeClient),
            patch.object(Session, "request", autospec=True, side_effect=self.respond),
        ):
            code, output = self.invoke(*ARGS)
        self.assertEqual(code, 0, output)
        self.assertEqual(len(claude_requests), 4)
        self.assertTrue(
            all(
                request["model"] == MODEL.partition(":")[2]
                for request in claude_requests
            )
        )
        self.assertNotIn(SENTINEL, json.dumps(claude_requests))
        self.assertEqual(
            self.validated_roots(),
            [slug + LIVE_MODEL_SUFFIX for slug in LIVE_MODEL_CASES],
        )
        self.assertEqual(output.count("https://smith.langchain.com/public/"), 2)
