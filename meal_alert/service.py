import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel

from .decision import DecisionError, decide, preference_candidate
from .domain import (
    KST,
    Household,
    MealCorrection,
    MealEvent,
    MealProposal,
    Need,
    normalized,
)
from .household_updates import classify
from .state import Action, Store

log = logging.getLogger(__name__)
ModelFactory = Callable[[MealEvent, bool], BaseChatModel]


class ProposalUnavailable(Exception):
    """The model could not generate a menu for this interaction."""


def build_payload(
    proposal: MealProposal,
    event: MealEvent,
    household: Household,
    suppressed: set[str],
) -> dict[str, Any]:
    pantry = {
        normalized(name)
        for name in household.pantry.confirmed + household.pantry.freezer
    }
    uncertain = {normalized(name) for name in household.pantry.uncertain}
    ingredients = proposal.ingredients
    available = [item for item in ingredients if normalized(item) in pantry]
    missing = [item for item in ingredients if normalized(item) not in pantry]
    verified_missing = [item for item in missing if normalized(item) not in uncertain]
    needs = sorted(
        [Need(name=item, needed_on=event.meal_date) for item in verified_missing]
        + [
            item
            for item in household.upcoming_needs
            if event.scheduled_at.date()
            <= item.needed_on
            <= event.scheduled_at.date() + timedelta(days=3)
            and normalized(item.name) not in pantry | uncertain
        ],
        key=lambda item: item.needed_on,
    )
    shopping = {}
    for need in needs:
        key = normalized(need.name)
        if key not in suppressed:
            shopping.setdefault(key, {"key": key, **need.model_dump(mode="json")})
    # Discord limits messages to 2000 characters. Keep planned purchases bounded.
    return {
        **proposal.model_dump(mode="json", include=set(MealProposal.model_fields)),
        "event": event.model_dump(mode="json"),
        "available": available,
        "missing": verified_missing,
        "uncertain": [item for item in missing if normalized(item) in uncertain],
        "shopping_items": list(shopping.values())[:12],
    }


def format_proposal(payload: dict[str, Any]) -> str:
    event = MealEvent.model_validate(payload["event"])
    meal = {"dinner": "저녁", "breakfast": "아침", "lunch": "점심"}[event.meal]
    recipe = "\n".join(
        f"{i}. {step}" for i, step in enumerate(payload["steps"], start=1)
    )
    available = ", ".join(payload["available"]) or "확인된 재료 없음"
    missing = ", ".join(payload["missing"])
    check = ", ".join(payload["uncertain"])
    lines = [
        f"**{event.meal_date.month}월 {event.meal_date.day}일 {meal} · {payload['menu']}**",
        payload["reason"],
        f"\n**레시피 · 약 {payload['minutes']}분**\n{recipe}",
        f"\n**있는 재료** {available}",
        f"**살 재료** {missing}" if missing else "오늘은 안 사도 돼요",
    ]
    if check:
        lines.append(f"**재고 확인이 필요한 재료** {check}")
    if preference := payload.get("preference"):
        lines.append(f"\n**이 취향을 기억할까요?** {preference}")
    return "\n".join(lines)


def format_shopping(payload: dict[str, Any]) -> str:
    items = "\n".join(
        f"- {item['name']} ({item['needed_on']} 필요)"
        for item in payload["shopping_items"]
    )
    return f"**장보기 목록에 담을까요?**\n{items}"


def format_breakfast_reminder(payload: dict[str, Any], *, confirmed: bool) -> str:
    if not confirmed:
        return "**어젯밤 아침 제안을 다시 보여 드려요.**\n" + format_proposal(payload)
    recipe = "\n".join(
        f"{index}. {step}" for index, step in enumerate(payload["steps"], start=1)
    )
    return f"**아침 리마인드 · {payload['menu']}**\n{recipe}"


class MealService:
    def __init__(
        self, store: Store, household_path: Path, model: ModelFactory, *, mode: str
    ):
        self.store = store
        self.household_path = household_path
        self.model = model
        self.mode = mode

    def household(self) -> Household:
        return Household.model_validate_json(
            self.household_path.read_text(encoding="utf-8")
        )

    def scheduled(self, event: MealEvent) -> bool:
        if not self.store.claim_slot(event, mode=self.mode):
            return False
        return self._prepare(event)

    def hold(self, event: MealEvent, reason: str) -> None:
        if self.store.claim_slot(event, mode=self.mode):
            self.store.log(event.key, "held", reason=reason, source="delivery_channel")

    def action(self, action: Action, proposal_id: int, message_id: int) -> bool:
        event = self.store.action_event(proposal_id, message_id, action)
        if event is None:
            return False
        if self.mode == "live" and event.meal_date < datetime.now(KST).date():
            self.store.log(
                event.key,
                "held",
                reason="지난 끼니의 버튼이에요.",
                proposal_id=proposal_id,
            )
            return False
        if action != "alternate":
            return self.store.answer(proposal_id, message_id, action)
        self.store.log(event.key, "alternate_requested", proposal_id=proposal_id)
        if not self._prepare(event, replacing=proposal_id, message_id=message_id):
            raise ProposalUnavailable(
                "다른 메뉴를 준비하지 못했어요. 잠시 뒤 다시 눌러 주세요."
            )
        return True

    def handle_text(
        self,
        message_id: int,
        text: str,
        *,
        reference_id: int | None = None,
        today: date | None = None,
    ) -> bool:
        if change := classify(text, today or datetime.now(KST).date()):
            return self.store.queue_household_change(message_id, text, change)
        if reference_id is not None and self.text_reply(reference_id, message_id, text):
            return True
        if not text.strip():
            return False
        return self.store.queue_clarification(message_id, text, reference_id)

    def text_reply(self, reference_id: int, reply_id: int, text: str) -> bool:
        text = text.strip()
        if not text or len(text) > 2000:
            return False
        today = datetime.now(KST).date() if self.mode == "live" else None
        claimed = self.store.claim_correction(reference_id, reply_id, text, today=today)
        if claimed is None:
            return False
        proposal_id, event, original = claimed
        if not self._prepare(
            event,
            replacing=proposal_id,
            message_id=reference_id,
            correction=MealCorrection(text, original),
        ):
            self.store.log(
                event.key,
                "correction_held",
                proposal_id=proposal_id,
                reply_id=reply_id,
                reason="수정 메뉴를 확정하지 못했어요.",
            )
            raise ProposalUnavailable(
                "수정 메뉴를 준비하지 못했어요. 새 답장으로 다시 보내 주세요."
            )
        return True

    def _prepare(
        self,
        event: MealEvent,
        *,
        replacing: int | None = None,
        message_id: int | None = None,
        correction: MealCorrection | None = None,
    ) -> bool:
        try:
            updates = self.store.household_updates()
            if hold := updates.hold_reason(event):
                source, reason = hold
                self.store.log(event.key, "held", reason=reason, source=source)
                return False
            household = self.household()
            preexisting = next(
                (
                    skip
                    for skip in household.skip_meals
                    if skip.date == event.meal_date and skip.meal == event.meal
                ),
                None,
            )
            if preexisting:
                self.store.log(
                    event.key, "held", reason=preexisting.reason, source="skip_meals"
                )
                return False
            # Lunch events are available to audit silence without creating a new notification slot.
            if event.meal == "lunch":
                self.store.log(
                    event.key,
                    "held",
                    reason="점심 알림은 예약하지 않았어요.",
                    source="schedule",
                )
                return False
            household.pantry = updates.pantry(household.pantry)
            away_dishes = updates.unavailable_away_dishes(household.pantry)
            history, excluded, suppressed = self.store.previous(event.key)
            remembered = self.store.preferences()
            excluded = excluded + [
                item["menu"]
                for item in history
                if item["state"] in ("replaced", "skipped")
            ]

            def record_read(evidence: dict[str, Any]) -> None:
                self.store.log(
                    event.key, "tool_called", tool="read_household", result=evidence
                )

            def record_tool(tool: str, status: str) -> None:
                self.store.log(event.key, "tool_called", tool=tool, status=status)

            proposal = decide(
                self.model(event, replacing is not None),
                event,
                household,
                history,
                excluded,
                record_read,
                record_tool,
                remembered=remembered,
                correction=correction,
                away_dishes=away_dishes,
            )
            payload = build_payload(proposal, event, household, suppressed)
            if correction is not None:
                candidate = preference_candidate(proposal, correction)
                known = {
                    normalized(item) for item in (*household.preferences, *remembered)
                }
                if candidate and normalized(candidate) not in known:
                    payload["preference"] = candidate
        except Exception as exc:  # noqa: BLE001 — abort unexpected model/tool failures without exposing provider output.
            reason = (
                str(exc)
                if isinstance(exc, DecisionError)
                else "메뉴 판단에 필요한 입력 또는 모델에 문제가 생겼어요."
            )
            self.store.log(
                event.key, "held", reason=reason, error_type=type(exc).__name__
            )
            log.warning("메뉴 준비 보류 (%s)", type(exc).__name__)
            return False
        return self.store.publish(
            event,
            payload,
            replacing=replacing,
            message_id=message_id,
            corrected=correction is not None,
        )
