"""Replay generation failures with a synthetic clock and no external writes."""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatResult

from .decision import ReplayModel, replay_model
from .domain import KST, MealEvent
from .kakao_notices import KakaoNotices
from .kakao_self import KakaoError, RecipeButtons
from .model_retries import RETRY_DELAY
from .service import MealService
from .state import Store
from .weekly_plan import replay_weekly_model


class TimeoutModel(ReplayModel):
    def _generate(self, *args: Any, **kwargs: Any) -> ChatResult:
        raise TimeoutError("synthetic private provider text")


def run_model_failure_replay(
    store: Store,
    household: Path,
    scope: Literal["meal", "week"],
    scenario: Literal["recovered", "failed", "kakao-failed"],
) -> int:
    meal = datetime(2026, 12, 21, 17, 30, tzinfo=KST)
    sunday = datetime(2026, 12, 20, 21, tzinfo=KST)
    now = meal if scope == "meal" else sunday
    generation_attempts = 0

    def model_for(event: MealEvent, alternate: bool) -> BaseChatModel:
        nonlocal generation_attempts
        generation_attempts += 1
        if generation_attempts == 1 or scenario != "recovered":
            return TimeoutModel(responses=[AIMessage(content="")])
        if scope == "week":
            return replay_weekly_model(event.meal_date)
        return replay_model(event, alternate, shopping=False)

    def send_kakao(line: str, _url: str, _buttons: RecipeButtons) -> None:
        if scenario == "kakao-failed":
            raise KakaoError("send")
        print(f"가상 카카오 · {line}")

    kakao = KakaoNotices(store, "https://example.com/board", send_kakao)
    service = MealService(
        store,
        household,
        model_for,
        mode="replay",
        weekly_mode=scope == "week",
        kakao=kakao,
        retry_clock=lambda: now,
    )
    if scope == "meal":
        event = MealEvent.matching(meal)
        assert event is not None
        service.scheduled(event)
    else:
        service.advance_weekly(sunday)
        now = sunday + timedelta(minutes=30)
        service.advance_weekly(now)

    def drain() -> None:
        while item := service.weekly.take_notice():
            if item[1].startswith(("17:30 [저녁] 제안을", "주간 식단 계획을 만들지")):
                print(f"가상 Discord · {item[1]}")
            service.weekly.finish_notice(item[0], True)
        while kakao.deliver_one(now):
            pass

    now += RETRY_DELAY - timedelta(seconds=1)
    service.run_model_retry(now)
    print(f"89초 시점까지 생성 시도 {generation_attempts}회")
    now += timedelta(seconds=1)
    service.run_model_retry(now)
    service.run_model_retry(now + RETRY_DELAY)
    print(f"90초 이후 생성 시도 {generation_attempts}회")
    drain()
    for row in store.audit():
        if row["action"].startswith(("model_retry", "kakao_failed")):
            kind = row["details"].get("failure_kind") or row["details"].get("reason")
            print(f"{row['action']}{f' · {kind}' if kind else ''}")
    return 0
