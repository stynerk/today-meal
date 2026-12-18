"""Replay the week-long workflow with reviewed inputs and in-process adapters."""

import json
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import discord
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from .decision import BREAKFAST_MAX_MINUTES, ReplayModel
from .delivery import dispatch_pending
from .discord_bot import MealBot, WeeklyButton, WeeklyEditModal
from .domain import KST, MealEvent
from .replay_board import ReplayBoard
from .service import MealService
from .state import Store
from .weekly_approval import CardKind, WeeklyTarget
from .weekly_plan import (
    PlannedMeal,
    WeeklyPlan,
    _replay_draft,
    generate_weekly_plan,
    replay_weekly_model,
)

START = date(2026, 12, 21)
NEXT_WEEK = START + timedelta(days=7)
APPROVAL_TIME = datetime(2026, 12, 21, 12, tzinfo=KST)
FEEDBACK = "두부 밥 · 둘째 안 먹음"
FIXED_SLOT = f"{START + timedelta(days=3)}:dinner"
FIXED_MENU = "유부초밥"


@dataclass(frozen=True)
class WeeklyCase:
    slug: str
    summary: str


WEEKLY_CASES = (
    WeeklyCase(
        "08-weekly-approved",
        "가상 가족이 정해 둔 끼니를 포함한 주간 계획을 승인해 14끼니를 보드에 올렸으며, 17시 30분에는 승인한 저녁을 새 모델 호출 없이 보냈습니다.",
    ),
    WeeklyCase(
        "09-assigned-silence",
        "가상 보드에 저녁 담당이 지정돼 17시 30분 Discord 제안을 보내지 않고 보류 이유를 기록했습니다.",
    ),
    WeeklyCase(
        "10-away-rescheduled",
        "가상 가족이 월요일 저녁 외식을 알려 와 기존 메뉴를 화요일로 옮긴 초안을 만들고, 확인을 받은 뒤 월요일 알림을 보류했습니다.",
    ),
    WeeklyCase(
        "11-weekly-shopping-declined",
        "가상 가족이 장보기 수정 창에서 우유를 빼 달라고 해 구매 후보에서 제거했고, 새 목록을 승인할 때도 우유는 담지 않았습니다.",
    ),
    WeeklyCase(
        "12-child-feedback",
        "가상 보드에서 둘째가 두부 밥을 먹지 않았다는 반응을 읽고, 그 결과를 사용한 모의 모델이 다음 주 첫 저녁을 감자 수프로 제안했습니다.",
    ),
    WeeklyCase(
        "13-weekly-button-edit",
        "가상 가족이 주간 계획의 수정 버튼과 입력 창으로 저녁을 바꾼 뒤 새 초안의 승인 버튼을 눌러 변경한 계획을 확정했습니다.",
    ),
)


class WeeklyReplayError(Exception):
    """A synthetic scenario did not produce the expected application result."""


def require(condition: object, context: str) -> None:
    if not condition:
        raise WeeklyReplayError(f"주간 재생 검증 실패 · {context}")


@dataclass
class ReplayMessage:
    id: int
    content: str
    view: discord.ui.View | None

    async def edit(self, *, view: discord.ui.View) -> None:
        self.view = view


@dataclass
class ReplayChannel:
    messages: list[ReplayMessage] = field(default_factory=list)

    async def send(
        self, content: str, *, view: discord.ui.View | None = None, **_: Any
    ) -> ReplayMessage:
        message = ReplayMessage(len(self.messages) + 100, content, view)
        self.messages.append(message)
        return message

    def card(self, target: WeeklyTarget) -> ReplayMessage:
        for message in reversed(self.messages):
            if message.view and any(
                isinstance(item, WeeklyButton) and item.target == target
                for item in message.view.children
            ):
                return message
        raise WeeklyReplayError("주간 재생 검증 실패 · Discord 초안 버튼 없음")


class ReplayBot(MealBot):
    def __init__(self, service: MealService, channel: ReplayChannel):
        super().__init__(service, channel_id=40, owner_id=41)
        self.replay_channel = channel

    def private_channel(self) -> discord.TextChannel:
        return cast(discord.TextChannel, self.replay_channel)


@dataclass
class ReplayResponse:
    modal: WeeklyEditModal | None = None
    reply: str = ""

    async def defer(self, **_: Any) -> None:
        pass

    async def send_modal(self, modal: WeeklyEditModal) -> None:
        self.modal = modal

    async def send_message(self, content: str, **_: Any) -> None:
        self.reply = content

    async def send(self, content: str, **_: Any) -> None:
        self.reply = content


def interaction(
    bot: ReplayBot, message: ReplayMessage, request_id: int, response: ReplayResponse
) -> discord.Interaction:
    return cast(
        discord.Interaction,
        SimpleNamespace(
            id=request_id,
            client=bot,
            user=SimpleNamespace(id=bot.owner_id),
            channel_id=bot.channel_id,
            message=message,
            response=response,
            followup=response,
            is_expired=lambda: False,
        ),
    )


async def press_button(
    bot: ReplayBot, message: ReplayMessage, label: str, request_id: int
) -> ReplayResponse:
    if message.view is None:
        raise WeeklyReplayError("주간 재생 검증 실패 · 버튼 카드 없음")
    button = next(
        (
            item
            for item in message.view.children
            if isinstance(item, WeeklyButton) and item.item.label == label
        ),
        None,
    )
    if button is None:
        raise WeeklyReplayError(f"주간 재생 검증 실패 · {label} 버튼 없음")
    response = ReplayResponse()
    entry = interaction(bot, message, request_id, response)
    match = button.template.fullmatch(button.custom_id)
    if match is None:
        raise WeeklyReplayError("주간 재생 검증 실패 · 지속형 버튼을 복원하지 못함")
    restored = await WeeklyButton.from_custom_id(entry, button.item, match)
    await restored.callback(entry)
    return response


async def edit_with_modal(bot: ReplayBot, source: ReplayMessage, text: str) -> str:
    opened = await press_button(bot, source, "수정", 701)
    modal = opened.modal
    if modal is None:
        raise WeeklyReplayError("주간 재생 검증 실패 · 수정 입력 창 없음")
    response = ReplayResponse()
    with patch.object(modal, "change", SimpleNamespace(value=text)):
        await modal.on_submit(interaction(bot, source, 702, response))
    return response.reply


class FeedbackReplayModel(ReplayModel):
    """Vary the fixture response only when the real tool returned the reaction."""

    responses: list[BaseMessage] = Field(default_factory=list)

    def _generate(
        self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs: Any
    ) -> ChatResult:
        read = next(
            (
                item.content
                for item in reversed(messages)
                if isinstance(item, ToolMessage) and item.name == "read_week_context"
            ),
            None,
        )
        if isinstance(read, str):
            context = json.loads(read)
            draft = _replay_draft(NEXT_WEEK)
            if FEEDBACK in context["preferences"]:
                source = next(
                    row
                    for row in draft.meals
                    if row.day == NEXT_WEEK + timedelta(days=1) and row.meal == "dinner"
                )
                target = next(
                    row
                    for row in draft.meals
                    if row.day == NEXT_WEEK and row.meal == "dinner"
                )
                target.proposal = source.proposal
            tool_call = {
                "name": "WeeklyDraft",
                "args": draft.model_dump(mode="json"),
                "id": "weekly-output",
            }
        else:
            tool_call = {"name": "read_week_context", "args": {}, "id": "read-week"}
        return ChatResult(
            generations=[
                ChatGeneration(message=AIMessage(content="", tool_calls=[tool_call]))
            ]
        )


def dinner(plan: WeeklyPlan, offset: int = 0) -> PlannedMeal:
    meal = plan.meal_for(plan.start + timedelta(days=offset), "dinner")
    if meal is None:
        raise WeeklyReplayError("주간 재생 검증 실패 · 저녁 끼니 없음")
    return meal


def dinner_event() -> MealEvent:
    event = MealEvent.matching(APPROVAL_TIME.replace(hour=17, minute=30))
    if event is None:
        raise WeeklyReplayError("주간 재생 검증 실패 · 저녁 이벤트 없음")
    return event


def approved_plan(service: MealService) -> WeeklyPlan:
    saved = service.weekly.plan_for(START)
    if saved is None:
        raise WeeklyReplayError("주간 재생 검증 실패 · 승인 계획 없음")
    return saved


def verify_decision(store: Store, action: str, event_key: str | None = None) -> None:
    require(
        any(
            row["action"] == action
            and (event_key is None or row["event_key"] == event_key)
            for row in store.audit()
        ),
        f"{action} 판단 기록 없음",
    )


async def run_weekly_trace(
    case: WeeklyCase,
    store: Store,
    household: Path,
    *,
    live_model: BaseChatModel | None = None,
) -> dict[str, Any]:
    board = ReplayBoard()
    generated = []

    def model(event: MealEvent, alternate: bool):
        week = event.meal_date
        generated.append(week)
        if live_model is not None:
            return live_model
        return FeedbackReplayModel() if week == NEXT_WEEK else replay_weekly_model(week)

    service = MealService(
        store, household, model, mode="replay", weekly_mode=True, board=board
    )
    channel = ReplayChannel()
    bot = ReplayBot(service, channel)
    fixed = {FIXED_SLOT: FIXED_MENU} if case.slug == "08-weekly-approved" else None
    try:
        draft_id, initial = service.create_weekly_draft(START, fixed)
        await bot.send_weekly_notices(cast(discord.TextChannel, channel))

        with patch("meal_alert.discord_bot.datetime", wraps=datetime) as clock:
            clock.now.return_value = APPROVAL_TIME
            evidence = await replay_decision(
                case, bot, board, initial, draft_id, generated
            )
    finally:
        await bot.close()

    return {
        "source": "synthetic-replay",
        "discord": "simulated",
        "notion": "simulated",
        "model": "live-response" if live_model is not None else "synthetic-response",
        **(
            {"validation": live_week_validation(initial, store)}
            if live_model is not None
            else {}
        ),
        "weekly_plans_generated": len(generated),
        "evidence": evidence,
        "shopping_list": store.shopping(),
    }


def live_week_validation(plan: WeeklyPlan, store: Store) -> dict[str, bool]:
    checks = {
        "fourteen_meals": len(plan.meals) == 14,
        "weekday_breakfast_ten_minutes": all(
            meal.proposal is None or meal.proposal.minutes <= BREAKFAST_MAX_MINUTES
            for meal in plan.meals
            if meal.meal == "breakfast" and meal.day.weekday() < 5
        ),
        "all_breakfast_backups": all(
            meal.backup for meal in plan.meals if meal.meal == "breakfast"
        ),
        "read_week_context": any(
            row["action"] == "tool_called"
            and row["details"].get("tool") == "read_week_context"
            for row in store.audit()
        ),
    }
    require(all(checks.values()), "실제 모델의 주간 계획 검증 실패")
    return checks


async def approve(
    bot: ReplayBot, draft_id: int, kind: CardKind, request_id: int
) -> str:
    card = bot.replay_channel.card(WeeklyTarget(draft_id, kind))
    require(card.view and card.view.is_persistent(), "지속형 승인 버튼 없음")
    return (await press_button(bot, card, "승인", request_id)).reply


def revised_draft(service: MealService, original_id: int) -> tuple[int, WeeklyPlan]:
    pending = service.weekly.pending(START)
    if pending is None or pending[0] == original_id:
        raise WeeklyReplayError("주간 재생 검증 실패 · 수정한 새 초안 없음")
    return pending


async def replay_decision(
    case: WeeklyCase,
    bot: ReplayBot,
    board: ReplayBoard,
    initial: WeeklyPlan,
    draft_id: int,
    generated: list[date],
) -> dict[str, Any]:
    service, channel = bot.meals, bot.replay_channel
    store = service.store
    board_service = service.board
    if board_service is None:
        raise WeeklyReplayError("주간 재생 검증 실패 · 보드 서비스 없음")
    event = dinner_event()

    if case.slug == "13-weekly-button-edit":
        entered = "월요일 저녁 카레"
        card = channel.card(WeeklyTarget(draft_id, "plan"))
        require(card.view and card.view.is_persistent(), "지속형 수정 버튼 없음")
        reply = await edit_with_modal(bot, card, entered)
        revised_id, revised = revised_draft(service, draft_id)
        require(dinner(revised).menu == "카레", "입력 창에서 바꾼 메뉴 없음")
        preview = next(
            (
                line
                for message in channel.messages
                for line in message.content.splitlines()
                if line.startswith("변경:")
            ),
            "",
        )
        require("→ 카레" in preview, "새 초안의 변경 끼니 요약 없음")
        confirmation = await approve(bot, revised_id, "plan", 703)
        require(approved_plan(service) == revised, "수정 계획 확정 실패")
        verify_decision(store, "weekly_change_prepared")
        verify_decision(store, "weekly_change_approved")
        return {
            "input": entered,
            "modal_reply": reply,
            "change_preview": preview,
            "original_dinner": dinner(initial).menu,
            "approved_dinner": dinner(revised).menu,
            "approval_reply": confirmation,
        }

    if case.slug == "10-away-rescheduled":
        entered = "오늘 저녁 외식"
        reply = service.weekly_text(705, entered, APPROVAL_TIME)
        revised_id, revised = revised_draft(service, draft_id)
        moved = dinner(initial).menu
        require(dinner(revised).skip_reason == "외식 일정", "외식 끼니 제외 실패")
        require(dinner(revised, 1).menu == moved, "월요일 메뉴를 화요일로 옮기지 않음")
        await bot.send_weekly_notices(cast(discord.TextChannel, channel))
        await approve(bot, revised_id, "plan", 706)
        require(approved_plan(service) == revised, "외식 반영 계획 확정 실패")
        require(
            not service.scheduled(event) and store.take_delivery() is None,
            "외식 알림 보류 실패",
        )
        verify_decision(store, "weekly_change_approved")
        verify_decision(store, "held", event.key)
        return {
            "input": entered,
            "text_reply": reply,
            "held_slot": event.key,
            "moved_menu": moved,
            "moved_to": dinner(revised, 1).key,
        }

    confirmation = await approve(bot, draft_id, "plan", 700)
    require(approved_plan(service) == initial, "원래 주간 계획 확정 실패")
    verify_decision(store, "weekly_plan_approved")

    if case.slug == "11-weekly-shopping-declined":
        card = channel.card(WeeklyTarget(draft_id, "shopping"))
        shopping = service.weekly.shopping_edit_source(draft_id, START)
        require(
            shopping and any(need.name == "우유" for need in shopping[2]),
            "우유 구매 후보 없음",
        )
        entered = "빼기: 우유"
        reply = await edit_with_modal(bot, card, entered)
        revised_id, revised = revised_draft(service, draft_id)
        require(revised == initial, "장보기만 수정했으나 메뉴가 바뀜")
        require(not store.shopping(), "승인 전에 장보기 목록에 담겼음")
        await approve(bot, revised_id, "plan", 703)
        shopping_reply = await approve(bot, revised_id, "shopping", 704)
        purchased = [item["name"] for item in store.shopping()]
        require(purchased and "우유" not in purchased, "장보기 제외를 유지하지 않음")
        verify_decision(store, "weekly_shopping_approved")
        return {
            "input": entered,
            "modal_reply": reply,
            "removed_item": "우유",
            "before_approval_items": 0,
            "approval_reply": shopping_reply,
            "approved_items": purchased,
        }

    board_service.poll(APPROVAL_TIME)
    require(len(board.rows) == 14, "보드에 일주일 끼니 쓰기 실패")
    if case.slug == "09-assigned-silence":
        board.rows[event.key] = replace(board.rows[event.key], owner="배우자")
        board_service.poll(APPROVAL_TIME + timedelta(minutes=5))
        require(
            not service.scheduled(event) and store.take_delivery() is None,
            "담당 있는 끼니 알림 보류 실패",
        )
        require(generated == [START], "저녁에 새로 모델이 호출됐음")
        verify_decision(store, "held", event.key)
        return {
            "input": "보드 담당 · 배우자",
            "held_slot": event.key,
            "discord_meal_sent": False,
        }

    if case.slug == "12-child-feedback":
        baseline = generate_weekly_plan(
            FeedbackReplayModel(), NEXT_WEEK, {}, [], [], [], lambda _: None
        )
        board.rows[event.key] = replace(
            board.rows[event.key], reactions={"둘째": "안 먹음"}
        )
        board_service.poll(APPROVAL_TIME + timedelta(minutes=5))
        require(
            FEEDBACK in board_service.feedback(NEXT_WEEK), "다음 주에 반응을 읽지 못함"
        )
        _, following = service.create_weekly_draft(NEXT_WEEK)
        require(
            dinner(following).menu == "감자 수프"
            and dinner(following).menu != dinner(baseline).menu,
            "아이 반응을 반영한 메뉴가 기준 메뉴와 같음",
        )
        return {
            "input": FEEDBACK,
            "next_week_start": NEXT_WEEK.isoformat(),
            "dinner_without_feedback": dinner(baseline).menu,
            "dinner_with_feedback": dinner(following).menu,
        }

    fixed = dinner(initial, 3)
    require(
        fixed.key == FIXED_SLOT
        and fixed.fixed_menu == FIXED_MENU
        and board.rows[FIXED_SLOT].menu == FIXED_MENU,
        "이미 정한 메뉴를 승인 계획과 보드에 유지하지 못함",
    )
    require(service.scheduled(event), "승인 저녁을 발송 대기열에 넣지 못함")
    sent = []

    async def send_meal(message: dict[str, Any], content: str) -> int:
        sent.append(message["payload"]["menu"])
        return (await channel.send(content)).id

    await dispatch_pending(store, send_meal)
    require(sent == [dinner(initial).menu], "승인된 메뉴 발송 실패")
    require(generated == [START], "저녁에 새로 모델이 호출됐음")
    verify_decision(store, "delivered", event.key)
    return {
        "input": "주간 계획 승인 버튼",
        "approval_reply": confirmation,
        "approved_meals": len(initial.meals),
        "board_meals": len(board.rows),
        "fixed_meal": f"목요일 저녁 · {fixed.fixed_menu}",
        "sent_dinner": sent[0],
        "dinner_model_calls": 0,
    }


EVIDENCE_LABELS = {
    "input": "입력",
    "modal_reply": "수정 응답",
    "change_preview": "새 카드 첫 줄",
    "original_dinner": "수정 전 저녁",
    "approved_dinner": "승인한 저녁",
    "approval_reply": "승인 응답",
    "text_reply": "글 답장 처리 응답",
    "held_slot": "보류한 끼니",
    "moved_menu": "옮긴 메뉴",
    "moved_to": "바뀐 끼니",
    "removed_item": "제외한 재료",
    "before_approval_items": "승인 전에 담긴 재료 수",
    "approved_items": "승인 뒤 담긴 재료",
    "discord_meal_sent": "끼니 알림 발송",
    "next_week_start": "다음 계획 시작일",
    "dinner_without_feedback": "반응 없을 때 저녁",
    "dinner_with_feedback": "반응을 반영한 저녁",
    "approved_meals": "승인한 끼니 수",
    "board_meals": "보드에 쓴 끼니 수",
    "fixed_meal": "이미 정한 끼니",
    "sent_dinner": "발송한 저녁",
    "dinner_model_calls": "저녁 이벤트의 모델 호출 수",
}


def evidence_value(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(value)
    if isinstance(value, bool):
        return "보냈습니다" if value else "보내지 않았습니다"
    return str(value)


def render_weekly_markdown(case: WeeklyCase, report: dict[str, Any]) -> str:
    lines = [
        case.summary,
        "",
        "## 재생 결과",
        "",
        "가상 가족 데이터와 모의 Discord·Notion·모델 응답을 사용했습니다.",
        "",
    ]
    lines.extend(
        f"- {EVIDENCE_LABELS[key]} · {evidence_value(value)}"
        for key, value in report["evidence"].items()
    )
    lines.extend(["", "## 판단 기록", ""])
    for row in report["trace"]:
        details = row["details"]
        description = details.get("reason") or details.get("tool") or row["event_key"]
        lines.append(f"{row['sequence']}. {row['action']} · {description}")
    lines.extend(["", f"[전체 판단 기록과 입력](./{case.slug}.json)", ""])
    return "\n".join(lines)
