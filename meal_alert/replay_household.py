from collections.abc import Callable
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

from .delivery import dispatch_pending
from .discord_bot import HOUSEHOLD_BUTTONS
from .domain import BREAKFAST_AT, DINNER_AT, KST, Household, MealEvent, MealProposal
from .replay_correction import CorrectionReplayModel
from .service import MealService
from .state import Store

TEXT_SILENCE = "text-planned-silence"
HOUSEHOLD_SCENARIO = "household-updates"
PLANNED_TEXT = "오늘 저녁은 버섯죽으로 정했어요."
KIT = "유부초밥 키트"
SOUP = "버섯국"


class HouseholdReplayModel(CorrectionReplayModel):
    use_outside_soup: bool = False

    def proposal(self, data: dict[str, Any]) -> MealProposal:
        if self.use_outside_soup:
            return MealProposal(
                menu=f"{SOUP}과 감자",
                minutes=10,
                reason="밖에서 먹은 국이 집에 남았다고 잘못 가정했어요.",
                steps=[f"{SOUP}을 데워 감자에 곁들여요."],
                ingredients=[SOUP, "감자"],
            )
        return MealProposal(
            menu="유부초밥과 감자",
            minutes=15,
            reason="가상 재고의 키트와 감자를 사용해요.",
            steps=["키트로 유부초밥을 만들고 익힌 감자를 곁들여요."],
            ingredients=[KIT, "감자"],
        )


async def run_household_replay(
    event: MealEvent,
    scenario: str,
    store: Store,
    *,
    household: Path,
    emit: Callable[[str], None],
) -> int:
    simulated: list[tuple[dict[str, Any], int]] = []
    calls = []

    def model_factory(meal: MealEvent, _alternate: bool) -> HouseholdReplayModel:
        calls.append(meal.key)
        return HouseholdReplayModel(use_outside_soup=meal.meal == "breakfast")

    service = MealService(store, household, model_factory, mode="replay")

    async def sender(message: dict[str, Any], content: str) -> int:
        message_id = 1001 + len(simulated)
        simulated.append((message, message_id))
        emit(content)
        if message["kind"] == "household":
            emit(" / ".join(label for _, label in HOUSEHOLD_BUTTONS))
        return message_id

    async def answer(confirm: bool) -> bool:
        await dispatch_pending(store, sender)
        if not simulated:
            return False
        requested, message_id = simulated[-1]
        if requested["kind"] != "household":
            return False
        emit("가상 확인 응답 · " + dict(HOUSEHOLD_BUTTONS)[confirm])
        return store.answer_household_change(requested["id"], message_id, confirm)

    emit("이벤트 재생 · 가상 데이터 · Discord 발송 없음")
    today = event.scheduled_at.date()
    if scenario == TEXT_SILENCE:
        emit(PLANNED_TEXT)
        if not service.handle_text(1, PLANNED_TEXT, today=today):
            return 1
        if store.household_updates().hold_reason(event) is not None or not await answer(
            True
        ):
            return 1
        if service.scheduled(event) or calls:
            return 1
        await dispatch_pending(store, sender)
        return int(len(simulated) != 1)

    sunday_offset = (today.weekday() + 1) % 7
    sunday = today - timedelta(days=sunday_offset or 7)
    when = datetime.combine(sunday, time(12), KST)
    lunch = MealEvent(scheduled_at=when, meal="lunch", meal_date=sunday)
    inputs = (
        (1, "오늘 점심은 버섯국이라 패스해도 돼", False),
        (2, "버섯국은 매주 일요일 점심에 ~ 주는 거라 집엔 없어", True),
        (3, "지금은 유부초밥 키트 있다", True),
    )
    base = Household.model_validate_json(household.read_text(encoding="utf-8")).pantry
    for source_id, message, confirm in inputs:
        before = store.household_updates()
        emit("가상 입력 · " + message)
        if not service.handle_text(source_id, message, today=sunday):
            return 1
        pending = store.household_updates()
        if pending.hold_reason(lunch) != before.hold_reason(lunch) or pending.pantry(
            base
        ) != before.pantry(base):
            return 1
        if not await answer(confirm):
            return 1
        if source_id == 1 and store.household_updates().hold_reason(lunch) is not None:
            return 1
    emit("확인 전 또는 ‘아니에요’ 뒤에는 일정과 재고가 바뀌지 않았습니다.")
    recurrence = store.household_updates().hold_reason(lunch)
    if recurrence is None or recurrence[0] != "confirmed_recurring_meal" or calls:
        return 1
    if any(
        MealEvent.matching(datetime.combine(sunday, at, KST)) is not None
        for at in (BREAKFAST_AT, time(12), DINNER_AT)
    ):
        return 1
    await dispatch_pending(store, sender)
    if len(simulated) != len(inputs):
        return 1
    emit(
        "일요일 점심 반복 일정은 저장됐습니다. 주말 시각 이벤트·읽기·모델 호출·끼니 발송 0건."
    )
    morning = MealEvent.matching(datetime.combine(today, BREAKFAST_AT, KST))
    if morning is None or service.scheduled(morning):
        return 1
    rejection = [
        row
        for row in store.audit()
        if row["event_key"] == morning.key and row["action"] == "held"
    ]
    if not rejection or "외식 음식" not in rejection[-1]["details"]["reason"]:
        return 1
    emit("집에 있다는 근거가 없는 버섯국을 넣은 모델 후보를 보류했습니다.")
    dinner_at = datetime.combine(today, DINNER_AT, KST)
    dinner = MealEvent.matching(dinner_at)
    if dinner is None or not service.scheduled(dinner):
        return 1
    await dispatch_pending(store, sender)
    message, _ = simulated[-1]
    payload = message["payload"]
    if (
        message["kind"] != "menu"
        or KIT not in payload["available"]
        or KIT in payload["missing"]
        or payload["shopping_items"]
        or SOUP in str(payload)
    ):
        return 1
    emit(
        "확인된 유부초밥 키트를 있는 재료에 반영했습니다. 살 재료와 장보기 목록에는 추가하지 않았습니다."
    )
    return 0
