import io
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

from meal_alert.kakao_login import (
    AUTHORIZE,
    CALLBACK_PATH,
    KakaoLoginError,
    kakao_login,
)
from meal_alert.kakao_self import REFRESH

CONFIG = (
    "KAKAO_REST_API_KEY=synthetic-app\n"
    "KAKAO_CLIENT_SECRET=synthetic-secret\n"
    "# keep this comment\n"
    "OTHER=kept\n"
)
SECRETS = (
    "synthetic-app",
    "synthetic-secret",
    "synthetic-code",
    "synthetic-access",
    "synthetic-refresh",
)


class Browser:
    """Pretend to be the user's browser: follow Kakao's redirect to the callback."""

    def __init__(self, answer):
        self.answer = answer
        self.authorize_url = ""

    def __call__(self, url: str) -> bool:
        self.authorize_url = url
        query = parse_qs(urlsplit(url).query)
        params = self.answer(query["state"][0])
        if params is not None:
            callback = query["redirect_uri"][0] + "?" + urlencode(params)
            threading.Thread(
                target=lambda: urlopen(callback, timeout=5).read(), daemon=True
            ).start()
        return True


class KakaoLoginTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / ".env"
        self.path.write_text(CONFIG, encoding="utf-8")
        self.path.chmod(0o600)
        self.post = Mock(
            return_value=(
                200,
                {
                    "access_token": "synthetic-access",
                    "refresh_token": "synthetic-refresh",
                    "scope": "talk_message",
                },
            )
        )
        self.output = io.StringIO()

    def login(self, answer, *, timeout=5.0):
        browser = Browser(answer)
        with redirect_stdout(self.output):
            kakao_login(
                self.path,
                port=0,
                timeout=timeout,
                post=self.post,
                open_browser=browser,
            )
        return browser

    def assert_no_secrets_printed(self, *extra: str):
        printed = self.output.getvalue() + "".join(extra)
        for value in SECRETS:
            self.assertNotIn(value, printed)

    def test_success_saves_tokens_keeps_other_lines_and_mode_600(self):
        browser = self.login(lambda state: {"code": "synthetic-code", "state": state})
        query = parse_qs(urlsplit(browser.authorize_url).query)
        self.assertTrue(browser.authorize_url.startswith(AUTHORIZE + "?"))
        self.assertEqual(query["scope"], ["talk_message"])
        self.assertTrue(query["redirect_uri"][0].endswith(CALLBACK_PATH))
        endpoint, form, token = self.post.call_args.args
        self.assertEqual(endpoint, REFRESH)
        self.assertIsNone(token)
        self.assertEqual(form["grant_type"], "authorization_code")
        self.assertEqual(form["code"], "synthetic-code")
        self.assertEqual(form["client_secret"], "synthetic-secret")
        self.assertEqual(form["redirect_uri"], query["redirect_uri"][0])
        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertIn("# keep this comment", lines)
        self.assertIn("OTHER=kept", lines)
        self.assertIn("KAKAO_ACCESS_TOKEN=synthetic-access", lines)
        self.assertIn("KAKAO_REFRESH_TOKEN=synthetic-refresh", lines)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertIn("저장했습니다.", self.output.getvalue())
        self.assert_no_secrets_printed()

    def test_denied_consent_saves_nothing(self):
        with self.assertRaisesRegex(KakaoLoginError, "취소") as caught:
            self.login(lambda state: {"error": "access_denied", "state": state})
        self.post.assert_not_called()
        self.assertEqual(self.path.read_text(encoding="utf-8"), CONFIG)
        self.assert_no_secrets_printed(str(caught.exception))

    def test_state_mismatch_saves_nothing(self):
        with self.assertRaisesRegex(KakaoLoginError, "state") as caught:
            self.login(lambda state: {"code": "synthetic-code", "state": "forged"})
        self.post.assert_not_called()
        self.assertEqual(self.path.read_text(encoding="utf-8"), CONFIG)
        self.assert_no_secrets_printed(str(caught.exception))

    def test_timeout_ends_without_saving(self):
        with self.assertRaisesRegex(KakaoLoginError, "동의가 없어"):
            self.login(lambda state: None, timeout=0.3)
        self.post.assert_not_called()
        self.assertEqual(self.path.read_text(encoding="utf-8"), CONFIG)

    def test_token_rejection_does_not_echo_values(self):
        self.post.return_value = (400, None)
        with self.assertRaisesRegex(KakaoLoginError, "거절") as caught:
            self.login(lambda state: {"code": "synthetic-code", "state": state})
        self.assertEqual(self.path.read_text(encoding="utf-8"), CONFIG)
        self.assert_no_secrets_printed(str(caught.exception))

    def test_missing_message_scope_is_rejected(self):
        self.post.return_value = (
            200,
            {
                "access_token": "synthetic-access",
                "refresh_token": "synthetic-refresh",
                "scope": "profile_nickname",
            },
        )
        with self.assertRaisesRegex(KakaoLoginError, "메시지 전송 동의"):
            self.login(lambda state: {"code": "synthetic-code", "state": state})
        self.assertEqual(self.path.read_text(encoding="utf-8"), CONFIG)

    def test_rejects_world_readable_env_file(self):
        self.path.chmod(0o644)
        with self.assertRaisesRegex(KakaoLoginError, "600"):
            self.login(lambda state: {"code": "synthetic-code", "state": state})
        self.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
