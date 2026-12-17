"""Replay approved Kakao notices without a Kakao account or HTTP requests."""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from .domain import KST
from .kakao_notices import KakaoFailure, KakaoNotices
from .kakao_self import (
    SELF_SEND,
    SELF_TEMPLATE,
    KakaoError,
    KakaoSelf,
    RecipeButtons,
    read_values,
)
from .replay_board import ReplayBoard
from .service import MealService
from .state import Store
from .weekly_plan import replay_weekly_model

REPLAY_BOARD_URL = "https://example.com/meal-board"
CARD_SCENARIOS = ("success", "text-fallback", "discord-fallback")
REPLAY_TEMPLATE_ID = 140080


def run_kakao_replay(
    store: Store,
    household: Path,
    failure: Literal["send", "refresh"] | None,
    *,
    card_scenario: str | None = None,
) -> int:
    if card_scenario is None:
        return _run_kakao_replay(store, household, failure)
    with TemporaryDirectory() as temp:
        env_file = Path(temp) / ".env"
        env_file.write_text(
            "KAKAO_REST_API_KEY=synthetic-app\n"
            "KAKAO_ACCESS_TOKEN=synthetic-access\n"
            "KAKAO_REFRESH_TOKEN=synthetic-refresh\n"
            f"KAKAO_TEMPLATE_ID={REPLAY_TEMPLATE_ID}\n",
            encoding="utf-8",
        )
        env_file.chmod(0o600)
        return _run_kakao_replay(
            store, household, failure, card_scenario=card_scenario, env_file=env_file
        )


def _run_kakao_replay(
    store: Store,
    household: Path,
    failure: Literal["send", "refresh"] | None,
    *,
    card_scenario: str | None = None,
    env_file: Path | None = None,
) -> int:
    start = date(2026, 12, 21)
    sunday = datetime(2026, 12, 20, 21, 45, tzinfo=KST)
    board = ReplayBoard()
    fail_at_next: Literal["send", "refresh"] | None = None
    fail_card = False
    fail_text = False

    def mock_post(url: str, form: dict[str, str], _token: str | None):
        nonlocal fail_card, fail_text
        if url == SELF_TEMPLATE:
            if fail_card:
                fail_card = False
                print("가상 카카오 · 카드 실패, 기존 글로 전환")
                return 400, {"result_code": -1}
            args = json.loads(form["template_args"])
            titles = [args[f"title{index}"] for index in range(1, 4)]
            print(
                f"가상 카카오 · 카드 {form['template_id']} · {args['header']} · "
                f"{' / '.join(title for title in titles if title)} · "
                f"이미지 {'있음' if any(args[f'img{index}'] for index in range(1, 4)) else '없음'}"
            )
            return 200, {"result_code": 0}
        if url == SELF_SEND and fail_text:
            fail_text = False
            print("가상 카카오 · 글 발송 실패")
            return 400, {"result_code": -1}
        return 200, {"result_code": 0}

    adapter = (
        KakaoSelf(
            env_file,
            post=mock_post,
            template_id=int(read_values(env_file)[1]["KAKAO_TEMPLATE_ID"]),
        )
        if env_file
        else None
    )

    def send_hj(text: str, url: str, recipes: RecipeButtons) -> None:
        nonlocal fail_at_next
        if fail_at_next is not None:
            stage, fail_at_next = fail_at_next, None
            raise KakaoError(stage)
        if adapter is not None:
            adapter.send(text, url, recipes)
        print(f"가상 카카오 · 본인\n{text}\n보드 {url}")
        for label, recipe in recipes:
            print(f"{label} {recipe}")

    def send_spouse(text: str, url: str, recipes: RecipeButtons) -> None:
        print(f"가상 카카오 · 배우자\n{text}\n보드 {url}")
        for label, recipe in recipes:
            print(f"{label} {recipe}")

    kakao = KakaoNotices(
        store,
        REPLAY_BOARD_URL,
        send_hj,
        replay_spouse=send_spouse,
        template=(adapter.template_id, adapter.send_template)
        if adapter and adapter.template_id is not None
        else None,
    )
    service = MealService(
        store,
        household,
        lambda _event, _alternate: replay_weekly_model(start),
        mode="replay",
        weekly_mode=True,
        board=board,
        kakao=kakao,
    )

    def send_notices(now: datetime) -> None:
        while result := kakao.deliver_one(now):
            if isinstance(result, KakaoFailure):
                print(f"가상 Discord 공지 · {result.discord_text}")

    draft_id, _ = service.create_weekly_draft(start)
    answer = service.weekly_text(1, f"주간 계획 승인 {draft_id}", sunday)
    if answer != "주간 식단을 승인했어요." or service.board is None:
        print("이미 실행한 재생 데이터베이스예요. 새 데이터 디렉터리로 재생해 주세요.")
        return 1
    print("가상 데이터 · 카카오와 Discord 네트워크 발송 없음")
    send_notices(sunday)
    service.board.poll(sunday)
    breakfast = f"{start}:breakfast"
    dinner = f"{start}:dinner"
    board.rows[breakfast] = replace(board.rows[breakfast], owner="H" + "J")
    board.rows[dinner] = replace(
        board.rows[dinner], owner="H" + "J" if adapter else "배우자"
    )
    service.board.poll(sunday + timedelta(minutes=5))
    for now in (
        sunday.replace(hour=22, minute=0),
        datetime(2026, 12, 21, 7, 30, tzinfo=KST),
        datetime(2026, 12, 21, 17, 30, tzinfo=KST),
    ):
        if now.hour == 22:
            fail_at_next = failure
            fail_card = card_scenario in ("text-fallback", "discord-fallback")
            fail_text = card_scenario == "discord-fallback"
        service.queue_kakao_at(now)
        send_notices(now)
    print("판단 기록")
    for row in store.audit():
        if row["action"].startswith("kakao_card_"):
            print(f"{row['event_key']} {row['action']}")
        elif row["action"].startswith("kakao_"):
            recipient = "본인" if row["details"]["recipient"] == "owner" else "배우자"
            print(f"{row['event_key']} {row['action']} · {recipient}")
    return 0
