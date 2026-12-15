import asyncio
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from .decision import replay_model
from .delivery import dispatch_pending
from .discord_bot import button_choices
from .domain import MealEvent
from .replay_correction import DURABLE_REPLY, TEMPORARY_REPLY, CorrectionReplayModel
from .service import MealService
from .state import BREAKFAST_REMINDER, Store

SAMPLE = Path(__file__).resolve().parent.parent / "examples" / "household.json"
CORRECTION_SAMPLE = SAMPLE.with_name("correction_household.json")
CORRECTION_SCENARIOS = ("correction-remember", "correction-once", "correction-one-off")
REMINDER_SCENARIOS = ("reminder-accepted", "reminder-unanswered", "reminder-skipped")
SCENARIOS = (
    "approve",
    "decline",
    "skip",
    "alternate",
    "no-shopping",
    *CORRECTION_SCENARIOS,
)


async def run_replay(
    event: MealEvent,
    scenario: str,
    store: Store,
    *,
    household: Path,
    emit: Callable[[str], None],
) -> int:
    correcting = scenario in CORRECTION_SCENARIOS

    def model_factory(current: MealEvent, alternate: bool):
        if correcting:
            return CorrectionReplayModel(
                follow_up=current.key != event.key,
                breakfast=current.meal == "breakfast",
            )
        return replay_model(current, alternate, scenario != "no-shopping")

    service = MealService(
        store,
        household,
        model_factory,
        mode="replay",
    )
    sent: list[tuple[int, int, str]] = []
    emit("이벤트 재생 · 가상 데이터 · Discord 발송 없음")

    async def simulated_discord(message: dict[str, Any], content: str) -> int:
        message_id = 1000 + message["id"]
        kind = message["kind"]
        emit(content)
        proposal_event = MealEvent.model_validate(message["payload"]["event"])
        labels = button_choices(
            kind,
            bool(message["payload"].get("preference")),
            tomorrow=proposal_event.meal == "breakfast",
        )
        emit(" / ".join(label for _, label in labels))
        sent.append((message["proposal_id"], message_id, kind))
        return message_id

    if not await asyncio.to_thread(service.scheduled, event):
        if scenario == "planned-silence":
            return 0
        emit(
            "이벤트를 보류했습니다. 같은 재생 DB의 중복 시각이거나 모델 판단이 보류됐습니다."
        )
        return 1
    await dispatch_pending(store, simulated_discord)
    proposal_id, message_id, _ = sent[0]
    trace_keys = {event.key}
    if correcting:
        reply = TEMPORARY_REPLY if scenario == "correction-one-off" else DURABLE_REPLY
        emit(f"가상 글 답장: {reply}")
        if not await asyncio.to_thread(
            service.text_reply, message_id, 9000 + message_id, reply
        ):
            return 1
        await dispatch_pending(store, simulated_discord)
        proposal_id, message_id, _ = sent[-1]
        if scenario != "correction-one-off":
            action = "remember" if scenario == "correction-remember" else "once"
            if not service.action(action, proposal_id, message_id):
                return 1
            emit("취향 선택: 기억하기" if action == "remember" else "취향 선택: 이번만")
        next_event = event.following()
        if not await asyncio.to_thread(service.scheduled, next_event):
            return 1
        trace_keys.add(next_event.key)
    elif scenario == "skip":
        service.action("skip", proposal_id, message_id)
    elif scenario == "alternate":
        await asyncio.to_thread(service.action, "alternate", proposal_id, message_id)
    else:
        service.action("accept", proposal_id, message_id)
    await dispatch_pending(store, simulated_discord)
    if scenario in ("approve", "decline") and sent[-1][2] == "shopping":
        proposal_id, message_id, _ = sent[-1]
        service.action(
            "approve" if scenario == "approve" else "decline", proposal_id, message_id
        )
    emit(f"장보기 목록 항목: {len(store.shopping())}")
    emit(
        "기록: "
        + ", ".join(
            row["action"] for row in store.audit() if row["event_key"] in trace_keys
        ),
    )
    return 0


async def run_reminder_replay(
    when: datetime, scenario: str, store: Store, *, emit: Callable[[str], None]
) -> int:
    event = MealEvent.breakfast_for(when.date())
    model_calls = 0
    sent: list[dict[str, Any]] = []

    def model_factory(current: MealEvent, alternate: bool):
        nonlocal model_calls
        model_calls += 1
        return replay_model(current, alternate, False)

    service = MealService(store, SAMPLE, model_factory, mode="replay")

    async def simulated_discord(message: dict[str, Any], content: str) -> int:
        emit(content)
        confirmed = (
            message["kind"] == BREAKFAST_REMINDER
            and message["proposal_state"] == "accepted"
        )
        if not confirmed:
            labels = button_choices(message["kind"], tomorrow=message["kind"] == "menu")
            emit(" / ".join(label for _, label in labels))
        sent.append(message)
        return 1000 + message["id"]

    emit("아침 리마인드 재생 · 가상 데이터 · Discord 발송 없음")
    emit(f"{event.scheduled_at.isoformat()} 아침 제안")
    if not await asyncio.to_thread(service.scheduled, event):
        return 1
    await dispatch_pending(store, simulated_discord)
    original = sent[0]
    if scenario == "reminder-accepted":
        if not service.action("accept", original["proposal_id"], 1000 + original["id"]):
            return 1
        emit("가상 응답 · 이대로 할게요")
    elif scenario == "reminder-skipped":
        if not service.action("skip", original["proposal_id"], 1000 + original["id"]):
            return 1
        emit("가상 응답 · 내일은 안 해요")
    else:
        emit("가상 응답 · 없음")
    emit(f"{when.isoformat()} 아침 리마인드")
    queued = store.queue_breakfast_reminder(when, mode="replay")
    await dispatch_pending(store, simulated_discord)
    if store.queue_breakfast_reminder(when, mode="replay") or model_calls != 1:
        return 1
    if scenario == "reminder-skipped":
        emit("건너뛰기로 아침 리마인드 발송 0건")
        return int(queued or len(sent) != 1)
    if (
        not queued
        or len(sent) != 2
        or sent[1]["proposal_id"] != original["proposal_id"]
    ):
        return 1
    emit("기존 아침 안내 재사용 · 추가 모델 호출 0건")
    return 0
