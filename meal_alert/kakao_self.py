"""Send a Kakao message to the account that authorized this app."""

import json
import os
import stat
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from .notion_board import NoRedirect

SELF_TEMPLATE = "https://kapi.kakao.com/v2/api/talk/memo/send"
SELF_SEND = "https://kapi.kakao.com/v2/api/talk/memo/default/send"
REFRESH = "https://kauth.kakao.com/oauth/token"
KEYS = {
    "KAKAO_REST_API_KEY",
    "KAKAO_ACCESS_TOKEN",
    "KAKAO_REFRESH_TOKEN",
    "KAKAO_CLIENT_SECRET",
    "KAKAO_TEMPLATE_ID",
}
Post = Callable[[str, dict[str, str], str | None], tuple[int, Any]]
RecipeButtons = tuple[tuple[str, str], ...]


class KakaoError(Exception):
    def __init__(self, stage: Literal["send", "refresh"]):
        super().__init__(stage)
        self.stage: Literal["send", "refresh"] = stage


def post_form(
    url: str,
    form: dict[str, str],
    token: str | None,
) -> tuple[int, Any]:
    headers = {"Content-Type": "application/x-www-form-urlencoded;charset=utf-8"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(
        url, data=urlencode(form).encode(), headers=headers, method="POST"
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            return response.status, json.load(response)
    except HTTPError as exc:
        with exc:
            return exc.code, None


def validate_env_file(path: Path) -> None:
    info = path.lstat()
    if (
        path.name != ".env"
        or not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.getuid()
    ):
        raise ValueError("카카오 비공개 .env 파일의 소유자와 600 권한을 확인하세요.")


def read_values(
    path: Path, *, require_auth: bool = True
) -> tuple[list[str], dict[str, str]]:
    validate_env_file(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    values: dict[str, str] = {}
    for line in lines:
        key, sep, value = line.partition("=")
        key = key.strip().removeprefix("export ")
        if not sep or key not in KEYS:
            continue
        value = value.strip()
        if value.startswith(("'", '"')) and value[0] == value[-1]:
            value = value[1:-1]
        if key in values or any(ch.isspace() for ch in value):
            raise ValueError("카카오 .env 설정을 확인하세요.")
        values[key] = value
    if require_auth and not (
        values.get("KAKAO_REST_API_KEY") and values.get("KAKAO_REFRESH_TOKEN")
    ):
        raise ValueError("카카오 .env 설정을 확인하세요.")
    return lines, values


def replace_tokens(path: Path, lines: list[str], tokens: dict[str, str]) -> None:
    pending = dict(tokens)
    updated = []
    for line in lines:
        key = line.partition("=")[0].strip().removeprefix("export ")
        updated.append(f"{key}={pending.pop(key)}" if key in pending else line)
    updated.extend(f"{key}={value}" for key, value in pending.items())
    temp_path = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as output:
            temp_path = Path(output.name)
            output.write("\n".join(updated) + "\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path:
            with suppress(FileNotFoundError):
                temp_path.unlink()


def token_from(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        raise KakaoError("refresh")
    return value


class KakaoSelf:
    def __init__(
        self,
        env_path: Path,
        *,
        post: Post = post_form,
        template_id: int | None = None,
    ):
        self._env_path = env_path
        self._post = post
        self.template_id = template_id

    def _refresh(self, lines: list[str], values: dict[str, str]) -> str:
        form = {
            "grant_type": "refresh_token",
            "client_id": values["KAKAO_REST_API_KEY"],
            "refresh_token": values["KAKAO_REFRESH_TOKEN"],
        }
        if secret := values.get("KAKAO_CLIENT_SECRET"):
            form["client_secret"] = secret
        try:
            status, payload = self._post(REFRESH, form, None)
            if status != 200 or not isinstance(payload, dict):
                raise KakaoError("refresh")
            tokens = {"KAKAO_ACCESS_TOKEN": token_from(payload, "access_token")}
            if "refresh_token" in payload:
                tokens["KAKAO_REFRESH_TOKEN"] = token_from(payload, "refresh_token")
            replace_tokens(self._env_path, lines, tokens)
        except (OSError, ValueError):
            raise KakaoError("refresh") from None
        return tokens["KAKAO_ACCESS_TOKEN"]

    def _send_once(
        self, url: str, form: dict[str, str], access_token: str
    ) -> tuple[int, Any]:
        try:
            return self._post(url, form, access_token)
        except (OSError, ValueError):
            raise KakaoError("send") from None

    def send(self, text: str, board_url: str, recipes: RecipeButtons = ()) -> None:
        board_link = {"web_url": board_url, "mobile_web_url": board_url}
        payload: dict[str, Any] = {
            "object_type": "text",
            "text": text,
            "link": board_link,
        }
        if recipes:
            buttons = [
                {"title": label, "link": {"web_url": url, "mobile_web_url": url}}
                for label, url in recipes
            ]
            if len(buttons) == 1:
                buttons.append({"title": "식단 보드 열기", "link": board_link})
            payload["buttons"] = buttons
        else:
            payload["button_title"] = "식단 보드 열기"
        self._send(
            SELF_SEND, {"template_object": json.dumps(payload, ensure_ascii=False)}
        )

    def send_template(self, template_id: int, arguments: dict[str, str]) -> None:
        self._send(
            SELF_TEMPLATE,
            {
                "template_id": str(template_id),
                "template_args": json.dumps(arguments, ensure_ascii=False),
            },
        )

    def _send(self, url: str, form: dict[str, str]) -> None:
        try:
            from fcntl import LOCK_EX, flock

            # Lock a stable file so multiple workers see a rotated token after .env is replaced.
            lock_path = self._env_path.with_name(".kakao-auth.lock")
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "r+") as lock:
                flock(lock, LOCK_EX)
                lines, values = read_values(self._env_path)
                existing = values.get("KAKAO_ACCESS_TOKEN")
                token = existing or self._refresh(lines, values)
                status, payload = self._send_once(url, form, token)
                if status == 401 and existing:
                    status, payload = self._send_once(
                        url, form, self._refresh(lines, values)
                    )
        except (ImportError, OSError, ValueError):
            raise KakaoError("refresh") from None
        if (
            status != 200
            or not isinstance(payload, dict)
            or type(payload.get("result_code")) is not int
            or payload["result_code"] != 0
        ):
            raise KakaoError("send")
