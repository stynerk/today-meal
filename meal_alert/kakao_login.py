"""One-command Kakao login that stores self-message tokens in a private .env."""

import secrets
import threading
import webbrowser
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from .kakao_self import REFRESH, Post, post_form, replace_tokens, validate_env_file

AUTHORIZE = "https://kauth.kakao.com/oauth/authorize"
CALLBACK_PATH = "/kakao/callback"
DEFAULT_PORT = 8765
DEFAULT_TIMEOUT = 300.0
LOGIN_KEYS = {"KAKAO_REST_API_KEY", "KAKAO_CLIENT_SECRET"}
DONE_PAGE = "식단 알리미 카카오 연결을 마쳤어요. 이 창은 닫아도 됩니다."
FAILED_PAGE = "식단 알리미 카카오 연결에 실패했어요. 터미널 안내를 확인하세요."


class KakaoLoginError(Exception):
    """Errors carry fixed Korean messages only, never codes, tokens or keys."""


def redirect_uri(port: int) -> str:
    return f"http://localhost:{port}{CALLBACK_PATH}"


def read_login_values(path: Path) -> tuple[list[str], dict[str, str]]:
    try:
        validate_env_file(path)
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        raise KakaoLoginError(
            "카카오 비공개 .env 파일의 경로, 소유자, 600 권한을 확인하세요."
        ) from None
    values: dict[str, str] = {}
    for line in lines:
        key, sep, value = line.partition("=")
        key = key.strip().removeprefix("export ")
        if not sep or key not in LOGIN_KEYS:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] in "'\"" and value[0] == value[-1]:
            value = value[1:-1]
        if not value or any(ch.isspace() for ch in value):
            raise KakaoLoginError(f"카카오 .env의 {key} 값을 확인하세요.")
        values[key] = value
    if "KAKAO_REST_API_KEY" not in values:
        raise KakaoLoginError("카카오 .env에 KAKAO_REST_API_KEY를 넣어 주세요.")
    return lines, values


class _Callback:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.query: dict[str, list[str]] | None = None


def _handler(callback: _Callback) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            url = urlsplit(self.path)
            if url.path != CALLBACK_PATH:
                self.send_response(404)
                self.end_headers()
                return
            query = parse_qs(url.query)
            ok = "code" in query and "error" not in query
            body = (DONE_PAGE if ok else FAILED_PAGE).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            if callback.query is None:
                callback.query = query
                callback.event.set()

        def log_message(self, format: str, *args: Any) -> None:
            # The default access log would print the code and state.
            return

    return Handler


def _single(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    return values[0] if values and len(values) == 1 and values[0] else None


def kakao_login(
    env_path: Path,
    *,
    port: int = DEFAULT_PORT,
    timeout: float = DEFAULT_TIMEOUT,
    post: Post = post_form,
    open_browser: Callable[[str], Any] = webbrowser.open,
    say: Callable[[str], None] = print,
) -> None:
    lines, values = read_login_values(env_path)
    callback = _Callback()
    try:
        server = HTTPServer(("127.0.0.1", port), _handler(callback))
    except OSError:
        raise KakaoLoginError(
            f"{port}번 포트를 열지 못했어요. 다른 프로그램이 쓰고 있는지 확인하세요."
        ) from None
    uri = redirect_uri(server.server_port)
    state = secrets.token_urlsafe(24)
    url = AUTHORIZE + "?" + urlencode(
        {
            "response_type": "code",
            "client_id": values["KAKAO_REST_API_KEY"],
            "redirect_uri": uri,
            "scope": "talk_message",
            "state": state,
        }
    )
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        say("브라우저에서 카카오 로그인과 메시지 전송 동의를 눌러 주세요.")
        say(f"Redirect URI: {uri}")
        if not open_browser(url):
            say("브라우저가 열리지 않았어요. 맥미니 브라우저에서 다시 실행해 주세요.")
        if not callback.event.wait(timeout):
            raise KakaoLoginError(
                f"{int(timeout // 60)}분 안에 동의가 없어 끝냈어요. 다시 실행해 주세요."
            )
    finally:
        server.shutdown()
        server.server_close()
    query = callback.query or {}
    if "error" in query:
        raise KakaoLoginError("카카오 동의가 취소됐어요. 다시 실행해 주세요.")
    received = _single(query, "state")
    if received is None or not secrets.compare_digest(received, state):
        raise KakaoLoginError("로그인 확인 값(state)이 맞지 않아 저장하지 않았어요.")
    code = _single(query, "code")
    if code is None:
        raise KakaoLoginError("카카오가 인가 코드를 보내지 않았어요.")
    form = {
        "grant_type": "authorization_code",
        "client_id": values["KAKAO_REST_API_KEY"],
        "redirect_uri": uri,
        "code": code,
    }
    if secret := values.get("KAKAO_CLIENT_SECRET"):
        form["client_secret"] = secret
    try:
        status, payload = post(REFRESH, form, None)
    except (OSError, ValueError):
        raise KakaoLoginError("카카오 토큰 서버에 연결하지 못했어요.") from None
    if status != 200 or not isinstance(payload, dict):
        raise KakaoLoginError(
            "카카오가 토큰 발급을 거절했어요. 앱 키와 Redirect URI 등록을 확인하세요."
        )
    tokens: dict[str, str] = {}
    for name, key in (
        ("access_token", "KAKAO_ACCESS_TOKEN"),
        ("refresh_token", "KAKAO_REFRESH_TOKEN"),
    ):
        value = payload.get(name)
        if not isinstance(value, str) or not value or any(
            ch.isspace() for ch in value
        ):
            raise KakaoLoginError("카카오 토큰 응답 형식이 예상과 달라요.")
        tokens[key] = value
    scopes = payload.get("scope")
    if isinstance(scopes, str) and "talk_message" not in scopes.split():
        raise KakaoLoginError(
            "카카오톡 메시지 전송 동의가 빠졌어요. 동의항목을 확인하고 다시 실행하세요."
        )
    try:
        replace_tokens(env_path, lines, tokens)
        env_path.chmod(0o600)
    except OSError:
        raise KakaoLoginError("토큰을 비공개 .env에 저장하지 못했어요.") from None
    say("저장했습니다.")
