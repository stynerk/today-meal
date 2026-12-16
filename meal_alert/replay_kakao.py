"""Replay approved Kakao notices without a Kakao account or HTTP requests."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

from .domain import KST
from .kakao_notices import KakaoFailure, KakaoNotices
from .kakao_self import KakaoError, RecipeButtons
from .replay_board import ReplayBoard
from .service import MealService
from .state import Store
from .weekly_plan import replay_weekly_model

REPLAY_BOARD_URL = "https://example.com/meal-board"


def run_kakao_replay(
    store: Store, household: Path, failure: Literal["send", "refresh"] | None
) -> int:
    start = date(2026, 12, 21)
    sunday = datetime(2026, 12, 20, 21, 45, tzinfo=KST)
    board = ReplayBoard()
    fail_at_next: Literal["send", "refresh"] | None = None

    def send_hj(text: str, url: str, recipes: RecipeButtons) -> None:
        nonlocal fail_at_next
        if fail_at_next is not None:
            stage, fail_at_next = fail_at_next, None
            raise KakaoError(stage)
        print(f"가상 카카오 · 본인\n{text}\n보드 {url}")
        for label, recipe in recipes:
            print(f"{label} {recipe}")

    def send_spouse(text: str, url: str, recipes: RecipeButtons) -> None:
        print(f"가상 카카오 · 배우자\n{text}\n보드 {url}")
        for label, recipe in recipes:
            print(f"{label} {recipe}")

    kakao = KakaoNotices(store, REPLAY_BOARD_URL, send_hj, replay_spouse=send_spouse)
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
    board.rows[dinner] = replace(board.rows[dinner], owner="배우자")
    service.board.poll(sunday + timedelta(minutes=5))
    for now in (
        sunday.replace(hour=22, minute=0),
        datetime(2026, 12, 21, 7, 30, tzinfo=KST),
        datetime(2026, 12, 21, 17, 30, tzinfo=KST),
    ):
        if now.hour == 22:
            fail_at_next = failure
        service.queue_kakao_at(now)
        send_notices(now)
    print("판단 기록")
    for row in store.audit():
        if row["action"].startswith("kakao_"):
            recipient = "본인" if row["details"]["recipient"] == "owner" else "배우자"
            print(f"{row['event_key']} {row['action']} · {recipient}")
    return 0
