import json
import os
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

from meal_alert.__main__ import ConfigurationError, configured_kakao
from meal_alert.kakao_self import REFRESH, SELF_SEND, KakaoError, KakaoSelf, post_form
from meal_alert.notion_board import NotionBoard

BOARD_URL = "https://example.com/weekly"
TEST_CONFIG = (
    "KAKAO_REST_API_KEY=synthetic-app\n"
    "KAKAO_ACCESS_TOKEN=synthetic-expired\n"
    "KAKAO_REFRESH_TOKEN=synthetic-old-refresh\n"
    "KAKAO_CLIENT_SECRET=synthetic-secret\n"
    "# keep this comment\n"
)


class KakaoSelfTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / ".env"
        self.path.write_text(TEST_CONFIG, encoding="utf-8")
        self.path.chmod(0o600)
        self.post = Mock()
        self.kakao = KakaoSelf(self.path, post=self.post)

    def test_posts_only_to_self_from_access_token_and_checks_result(self):
        self.post.return_value = (200, {"result_code": 0})
        self.kakao.send("저녁 · 옥수수", BOARD_URL)
        endpoint, form, token = self.post.call_args.args
        self.assertEqual(endpoint, SELF_SEND)
        self.assertEqual(token, "synthetic-expired")
        self.assertEqual(
            json.loads(form["template_object"]),
            {
                "object_type": "text",
                "text": "저녁 · 옥수수",
                "button_title": "식단 보드 열기",
                "link": {"web_url": BOARD_URL, "mobile_web_url": BOARD_URL},
            },
        )

    def test_recipe_button_preserves_board_link_in_kakao_payload(self):
        self.post.return_value = (200, {"result_code": 0})
        recipe = "https://www.10000recipe.com/recipe/list.html?q=tofu"
        self.kakao.send("저녁", BOARD_URL, (("레시피", recipe),))
        template = json.loads(self.post.call_args.args[1]["template_object"])
        self.assertEqual(template["link"]["web_url"], BOARD_URL)
        self.assertEqual(
            [button["link"]["web_url"] for button in template["buttons"]],
            [recipe, BOARD_URL],
        )

    def test_refresh_rotates_atomically_and_a_new_adapter_reads_rotated_token(self):
        self.post.side_effect = [
            (401, None),
            (
                200,
                {
                    "access_token": "synthetic-new-token",
                    "refresh_token": "synthetic-new-refresh",
                },
            ),
            (200, {"result_code": 0}),
        ]
        self.kakao.send("아침", BOARD_URL)
        calls = [call.args for call in self.post.call_args_list]
        self.assertEqual([call[0] for call in calls], [SELF_SEND, REFRESH, SELF_SEND])
        self.assertEqual(
            calls[1],
            (
                REFRESH,
                {
                    "grant_type": "refresh_token",
                    "client_id": "synthetic-app",
                    "refresh_token": "synthetic-old-refresh",
                    "client_secret": "synthetic-secret",
                },
                None,
            ),
        )
        self.assertEqual(calls[2][2], "synthetic-new-token")
        contents = self.path.read_text()
        self.assertIn("KAKAO_REFRESH_TOKEN=synthetic-new-refresh", contents)
        self.assertIn("# keep this comment", contents)
        self.assertNotIn("synthetic-old-refresh", contents)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        second_post = Mock(return_value=(200, {"result_code": 0}))
        KakaoSelf(self.path, post=second_post).send("저녁", BOARD_URL)
        self.assertEqual(second_post.call_args.args[2], "synthetic-new-token")

    def test_missing_access_refreshes_without_removing_unchanged_refresh_token(self):
        self.path.write_text(
            TEST_CONFIG.replace("KAKAO_ACCESS_TOKEN=synthetic-expired\n", "")
        )
        self.post.side_effect = [
            (200, {"access_token": "synthetic-token"}),
            (200, {"result_code": 0}),
        ]
        self.kakao.send("아침", BOARD_URL)
        self.assertEqual(
            [call.args[0] for call in self.post.call_args_list], [REFRESH, SELF_SEND]
        )
        self.assertIn(
            "KAKAO_REFRESH_TOKEN=synthetic-old-refresh", self.path.read_text()
        )

    def test_failed_refresh_and_ambiguous_send_do_not_retry(self):
        self.post.side_effect = [
            (401, None),
            (400, {"error_description": "synthetic-secret"}),
        ]
        with self.assertRaisesRegex(KakaoError, r"^refresh$"):
            self.kakao.send("아침", BOARD_URL)
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(self.path.read_text(), TEST_CONFIG)
        self.post.reset_mock()
        self.post.side_effect = TimeoutError("synthetic-secret")
        with self.assertRaisesRegex(KakaoError, r"^send$"):
            self.kakao.send("저녁", BOARD_URL)
        self.post.assert_called_once()

    def test_nonzero_or_bad_result_is_held_without_refresh(self):
        for payload in ({"result_code": 3}, {"result_code": False}, {}, None):
            with self.subTest(payload=payload):
                self.post.reset_mock()
                self.post.return_value = (200, payload)
                with self.assertRaisesRegex(KakaoError, r"^send$"):
                    self.kakao.send("저녁", BOARD_URL)
                self.post.assert_called_once()

    def test_failed_token_persistence_never_sends_with_unrecorded_rotation(self):
        self.post.side_effect = [
            (401, None),
            (
                200,
                {
                    "access_token": "synthetic-token",
                    "refresh_token": "synthetic-rotated",
                },
            ),
        ]
        with (
            patch(
                "meal_alert.kakao_self.os.replace",
                side_effect=OSError("synthetic-secret"),
            ),
            self.assertRaisesRegex(KakaoError, r"^refresh$"),
        ):
            self.kakao.send("아침", BOARD_URL)
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(self.path.read_text(), TEST_CONFIG)
        self.assertEqual(
            sorted(p.name for p in self.path.parent.iterdir()),
            [".env", ".kakao-auth.lock"],
        )

    def test_insecure_token_file_stops_before_network(self):
        self.path.chmod(0o644)
        with self.assertRaisesRegex(KakaoError, r"^refresh$"):
            self.kakao.send("아침", BOARD_URL)
        self.post.assert_not_called()

    def test_wire_encoding_and_bearer_header(self):
        opener = Mock()
        response = Mock()
        response.status = 200
        response.read.return_value = b'{"result_code": 0}'
        opener.open.return_value = nullcontext(response)
        with patch("meal_alert.kakao_self.build_opener", return_value=opener):
            self.assertEqual(
                post_form(SELF_SEND, {"template_object": "옥수수"}, "synthetic"),
                (
                    200,
                    {"result_code": 0},
                ),
            )
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, SELF_SEND)
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.headers["Authorization"], "Bearer synthetic")
        self.assertEqual(
            parse_qs(request.data.decode()), {"template_object": ["옥수수"]}
        )

    def test_opt_in_and_preflight_validate_only_local_test_config(self):
        board = Mock(spec=NotionBoard)
        with patch.dict(os.environ, {"KAKAO_ENV_FILE": "", "KAKAO_BOARD_URL": ""}):
            self.assertIsNone(configured_kakao(board))
        env = {"KAKAO_ENV_FILE": str(self.path), "KAKAO_BOARD_URL": BOARD_URL}
        with patch.dict(os.environ, env):
            configured = configured_kakao(board, check=True)
            assert configured is not None
            self.assertIsNone(configured[0].template_id)
            with self.path.open("a", encoding="utf-8") as config:
                config.write("KAKAO_TEMPLATE_ID=140080\n")
            configured = configured_kakao(board, check=True)
            assert configured is not None
            self.assertEqual(configured[0].template_id, 140080)
            with self.assertRaises(ConfigurationError):
                configured_kakao(None, check=True)
            self.path.write_text("KAKAO_REFRESH_TOKEN=synthetic-secret")
            with self.assertRaises(ConfigurationError) as fail:
                configured_kakao(board, check=True)
            self.assertNotIn("synthetic-secret", str(fail.exception))
