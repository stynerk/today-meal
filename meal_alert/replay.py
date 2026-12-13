import asyncio
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

from .decision import replay_model
from .delivery import dispatch_pending
from .discord_bot import button_choices
from .domain import MealEvent
from .replay_correction import DURABLE_REPLY, TEMPORARY_REPLY, CorrectionReplayModel
from .service import MealService
from .state import Store

SAMPLE = Path(__file__).resolve().parent.parent / "examples" / "household.json"
CORRECTION_SAMPLE = SAMPLE.with_name("correction_household.json")
CORRECTION_SCENARIOS = ("correction-remember", "correction-once", "correction-one-off")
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
            return CorrectionReplayModel(follow_up=current.key != event.key)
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
        labels = button_choices(kind, bool(message["payload"].get("preference")))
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
        when_next = event.scheduled_at.replace(hour=22)
        if event.meal == "breakfast":
            when_next = (event.scheduled_at + timedelta(days=1)).replace(hour=17)
        next_event = MealEvent.matching(when_next)
        if next_event is None or not await asyncio.to_thread(
            service.scheduled, next_event
        ):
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
