import logging
import re
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel

from .board_service import BoardClient, BoardService
from .board_shopping import board_needs, shopping_name
from .decision import DecisionError, decide, preference_candidate
from .domain import (
    KST,
    Household,
    MealCorrection,
    MealEvent,
    MealProposal,
    Need,
    Pantry,
    breakfast_reminder_at,
    normalized,
)
from .household_updates import AWAY, classify
from .kakao_notices import RECIPIENTS, KakaoNotices, Recipient
from .model_failures import FailureKind, ModelCallError
from .model_retries import ModelRetries
from .notion_board import NotionBoardError
from .state import Action, Store
from .weekly_changes import (
    WeeklyChangeError,
    parse_weekly_change,
    propose_weekly_change,
    shopping_changes,
)
from .weekly_pantry import weekly_pantry
from .weekly_plan import WeeklyPlan, generate_weekly_plan, weekly_needs
from .weekly_store import WeeklyStateChanged, WeeklyStore

log = logging.getLogger(__name__)
ModelFactory = Callable[[MealEvent, bool], BaseChatModel]
WEEKLY_FAILURE_NOTICE = "주간 식단 계획을 만들지 못했어요."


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
        f"**{event.meal_date.month}월 {event.meal_date.day}일 [{meal}] {payload['menu']}**",
        payload["reason"],
        f"\n**레시피 · 약 {payload['minutes']}분**\n{recipe}",
        f"\n**있는 재료** {available}",
        f"**살 재료** {missing}" if missing else "오늘은 안 사도 돼요",
    ]
    if check:
        lines.append(f"**재고 확인이 필요한 재료** {check}")
    if preference := payload.get("preference"):
        lines.append(f"\n**이 취향을 기억할까요?** {preference}")
    if backup := payload.get("breakfast_backup"):
        lines.append(f"\n**2분 늦잠 세트** {', '.join(backup)}")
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
    summary = f"**[아침] {payload['menu']} · 리마인드**\n{recipe}"
    if backup := payload.get("breakfast_backup"):
        summary += f"\n**2분 늦잠 세트** {', '.join(backup)}"
    return summary


class MealService:
    def __init__(
        self,
        store: Store,
        household_path: Path,
        model: ModelFactory,
        *,
        mode: str,
        weekly_mode: bool = False,
        board: BoardClient | None = None,
        board_members: Iterable[str] = (),
        kakao: KakaoNotices | None = None,
        retry_clock: Callable[[], datetime] | None = None,
    ):
        self.store = store
        self.household_path = household_path
        self.model = model
        self.mode = mode
        self.weekly_mode = weekly_mode
        self.weekly = WeeklyStore(store)
        self.board = BoardService(store, board, board_members) if board else None
        self.kakao = kakao
        self.model_retries = ModelRetries(store)
        self.retry_clock = retry_clock or (lambda: datetime.now(KST))
        self.retry_model_failures = mode == "live" or retry_clock is not None

    def household(self) -> Household:
        return Household.model_validate_json(
            self.household_path.read_text(encoding="utf-8")
        )

    def scheduled(self, event: MealEvent) -> bool:
        if not self.store.claim_slot(event, mode=self.mode):
            return False
        try:
            return self._scheduled(
                event, propagate_model_failure=self.retry_model_failures
            )
        except ModelCallError as exc:
            self.model_retries.schedule(
                event.key,
                {"meal": event.model_dump(mode="json")},
                exc.kind,
                self.retry_clock(),
            )
            return False

    def _scheduled(self, event: MealEvent, *, propagate_model_failure: bool) -> bool:
        if self.board and (reason := self.board.hold_reason(event)):
            self.store.log(event.key, "held", source="board", reason=reason)
            return False
        planned = self.weekly.meal_for(event.meal_date, event.meal)
        if self.weekly_mode or planned is not None:
            reason = None
            source = "confirmed_planned_meal"
            hold = self.store.household_updates().hold_reason(event)
            if hold:
                source, _ = hold
                reason = "이미 확인한 끼니 일정이에요."
            elif planned is None:
                source = "weekly_plan"
                reason = "승인된 주간 계획에 이 끼니가 없어요."
            elif planned.fixed_menu is not None:
                reason = "이미 정한 끼니에요."
            elif planned.skip_reason is not None:
                reason = planned.skip_reason
            if reason is not None:
                self.store.log(event.key, "held", source=source, reason=reason)
                return False
            if planned is None or planned.proposal is None:
                return False
            try:
                household = self.household()
            except (ValueError, OSError):
                self.store.log(
                    event.key,
                    "held",
                    source="weekly_plan",
                    reason="끼니 알림에 필요한 로컬 설정을 읽지 못했어요.",
                )
                return False
            if any(
                skip.date == event.meal_date and skip.meal == event.meal
                for skip in household.skip_meals
            ):
                self.store.log(
                    event.key, "held", source="skip_meals", reason="이미 정한 끼니에요."
                )
                return False
            approved = self.weekly.approved_inventory(event.meal_date)
            if self.board:
                checked = {
                    normalized(item) for item in self.board.inventory(event.meal_date)
                }
                approved.extend(
                    item
                    for item in planned.proposal.ingredients
                    if normalized(shopping_name(item)) in checked
                )
            household = household.model_copy(
                update={
                    "pantry": Pantry(
                        confirmed=approved,
                        uncertain=household.pantry.uncertain,
                    ),
                    "upcoming_needs": [],
                }
            )
            payload = build_payload(planned.proposal, event, household, set())
            # Weekly approval, not the meal card, controls the shopping list.
            payload["shopping_items"] = []
            if planned.backup:
                payload["breakfast_backup"] = planned.backup
            return self.store.publish(event, payload)
        return self._prepare(event, propagate_model_failure=propagate_model_failure)

    def queue_breakfast_reminder(
        self, when: datetime, *, unavailable: str | None = None
    ) -> bool:
        approved_plan = None
        if self.board and unavailable is None:
            unavailable = self.board.hold_reason(MealEvent.breakfast_for(when.date()))
        if self.weekly_mode and unavailable is None:
            day = when.date()
            event = MealEvent.breakfast_for(day)
            meal = self.weekly.meal_for(day, "breakfast")
            if meal is None:
                unavailable = "승인된 주간 계획에 이 아침이 없어요."
            elif meal.proposal is None or self.store.household_updates().hold_reason(
                event
            ):
                unavailable = "이미 정하거나 건너뛴 아침이에요."
            else:
                approved_plan = {
                    **meal.proposal.model_dump(mode="json"),
                    "event": event.model_dump(mode="json"),
                    "breakfast_backup": meal.backup,
                }
        return self.store.queue_breakfast_reminder(
            when, mode=self.mode, unavailable=unavailable, approved_plan=approved_plan
        )

    def queue_kakao_at(self, now: datetime) -> None:
        if self.kakao is None:
            return
        reminder = breakfast_reminder_at(now)
        event = (
            MealEvent.breakfast_for(reminder.date())
            if reminder
            else MealEvent.matching(now)
        )
        if event is None:
            return
        at = reminder or event.scheduled_at
        if self.kakao.meal_recorded(event.key, at):
            return
        planned = self.weekly.meal_for(event.meal_date, event.meal)
        recipients: tuple[Recipient, ...] = RECIPIENTS
        reason = None
        if planned is None or planned.proposal is None:
            reason = "승인된 주간 계획에 조리할 메뉴가 없어요."
        elif self.store.household_updates().hold_reason(event):
            reason = "이미 확인한 끼니 일정이에요."
        elif reminder and self.store.latest_proposal_state(event.key) == "skipped":
            reason = "전날 아침 제안에서 건너뛰기를 골랐어요."
        else:
            try:
                if any(
                    skip.date == event.meal_date and skip.meal == event.meal
                    for skip in self.household().skip_meals
                ):
                    reason = "이미 정한 끼니예요."
            except (OSError, ValueError):
                reason = "끼니 알림에 필요한 로컬 설정을 읽지 못했어요."
        if reason is None and self.board:
            try:
                assignment = self.board.assignment(event)
            except NotionBoardError:
                assignment = "unavailable"
            if assignment == "away":
                reason = "노션 보드에 외식으로 표시된 끼니예요."
            elif assignment == "unknown":
                reason = "담당을 맡겠다는 댓글의 수신자를 확인하지 못했어요."
            elif assignment == "owner":
                recipients = ("owner",)
            elif assignment == "spouse":
                recipients = ("spouse",)
            elif assignment == "unavailable":
                reason = "노션 보드에서 끼니 담당을 확인하지 못했어요."
        self.kakao.queue_meal(
            event.key,
            at,
            planned,
            () if reason else recipients,
            reason,
        )

    def create_weekly_draft(
        self,
        start: date,
        fixed: dict[str, str] | None = None,
        *,
        model: BaseChatModel | None = None,
        excluded: dict[str, str] | None = None,
        today: date | None = None,
    ) -> tuple[int, WeeklyPlan]:
        fixed = fixed or {}
        excluded = dict(excluded or {})
        pending = self.weekly.pending(start)
        context = self.weekly.context(start)
        household = self.household()
        updates = self.store.household_updates()
        for offset in range(7):
            day = start + timedelta(days=offset)
            for meal in ("breakfast", "dinner"):
                key = f"{day}:{meal}"
                if key in fixed or key in excluded:
                    continue
                recurring = updates.recurring.get(f"{day.weekday()}:{meal}")
                reason = updates.planned.get(key) or (
                    recurring.reason if recurring else ""
                )
                if skip := next(
                    (
                        item
                        for item in household.skip_meals
                        if item.date == day and item.meal == meal
                    ),
                    None,
                ):
                    excluded[key] = (
                        "외식 일정" if re.search(AWAY, skip.reason) else "안 먹는 끼니"
                    )
                elif reason:
                    if re.search(AWAY, reason):
                        excluded[key] = "외식 일정"
                    elif "건너뛰" in reason or "패스" in reason:
                        excluded[key] = "안 먹는 끼니"
                    else:
                        excluded[key] = "이미 정한 끼니"
        preferences = [*household.preferences, *self.store.preferences()]
        approved = list(context.approved)
        if self.board:
            feedback = self.board.feedback(start)
            checked = self.board.inventory(start)
            self.store.log(
                f"{start}:week",
                "tool_called",
                tool="read_board",
                result={
                    "feedback_count": len(feedback),
                    "approved_item_count": len(checked),
                },
            )
            preferences.extend(feedback)
            approved.extend(checked)
        if context.deferred:
            preferences.append(
                "다음 계획에서 검토할 재료: " + ", ".join(context.deferred)
            )
        stock = weekly_pantry(
            updates.pantry(household.pantry),
            today=today
            or (start if self.mode == "replay" else datetime.now(KST).date()),
            confirmed_inventory=approved,
        )

        def record_read(evidence: dict[str, Any]) -> None:
            self.store.log(
                f"{start}:week",
                "tool_called",
                tool="read_week_context",
                result=evidence,
            )

        slots = {meal.key: meal for meal in pending[1].meals} if pending else {}
        if (
            pending
            and all(
                key in slots and slots[key].fixed_menu == menu
                for key, menu in fixed.items()
            )
            and all(
                key in slots and slots[key].skip_reason == reason
                for key, reason in excluded.items()
            )
        ):
            plan = pending[1]
        else:
            plan = generate_weekly_plan(
                model or self.model(MealEvent.breakfast_for(start), False),
                start,
                fixed,
                context.existing,
                stock.available,
                preferences,
                record_read,
                excluded=excluded,
            )
        candidates = (board_needs if self.board else weekly_needs)(plan, [])
        needs, confirm_needs = stock.split_needs(candidates)
        ident = self.weekly.save_draft(
            plan,
            needs,
            context.revision,
            expected_pending=pending[0] if pending else None,
            confirm_needs=confirm_needs,
        )
        return ident, plan

    def generate_weekly_event(
        self,
        start: date,
        fixed: dict[str, str],
        *,
        excluded: dict[str, str] | None = None,
        today: date | None = None,
        manual: bool = False,
    ) -> tuple[tuple[int, WeeklyPlan] | None, datetime | None]:
        key = f"{start}:week"
        if manual:
            # Only an explicit command reopens a failed week; the Sunday path keeps one retry.
            self.model_retries.reopen_failed(key)
        if self.model_retries.state(key) == "done":
            return self.weekly.pending(start), None
        lease = self.model_retries.begin_week(key, self.retry_clock())
        if lease is None:
            return None, self.model_retries.pending_at(key)
        try:
            existing = self.weekly.pending(start)
            return self.create_weekly_draft(
                start, fixed, excluded=excluded, today=today
            ), None
        except ModelCallError as exc:
            due_at = self.model_retries.schedule(
                key,
                {
                    "start": start.isoformat(),
                    "fixed": fixed,
                    "excluded": excluded or {},
                    "previous_draft_id": existing[0] if existing is not None else None,
                },
                exc.kind,
                self.retry_clock(),
            )
            return None, due_at
        finally:
            self.model_retries.end_week_start(key, lease)

    def advance_weekly(self, now: datetime) -> None:
        self.weekly.ask_sunday(now)
        question = self.weekly.take_question(now)
        if question is None:
            return
        succeeded = False
        state = None
        try:
            result, _ = self.generate_weekly_event(
                question.start,
                question.fixed,
                excluded=question.excluded,
                today=now.date(),
            )
            state = self.model_retries.state(f"{question.start}:week")
            succeeded = result is not None or state == "done"
        finally:
            if state != "initial":
                self.weekly.finish_question(
                    question,
                    succeeded,
                    retrying=state in ("pending", "running", "recovering"),
                )

    def run_model_retry(
        self, now: datetime, *, key: str | None = None
    ) -> tuple[int, WeeklyPlan] | None:
        retry = self.model_retries.claim(now, key)
        if retry is None:
            return None
        kind: FailureKind | None = None
        result = None
        event = (
            MealEvent.model_validate(retry.payload["meal"])
            if "meal" in retry.payload
            else None
        )
        start = date.fromisoformat(retry.payload["start"]) if event is None else None
        today = now.astimezone(KST).date()
        expired = (
            event.scheduled_at.astimezone(KST).date() != today
            if event
            else start is not None and today >= start + timedelta(days=7)
        )
        if not expired:
            try:
                if retry.interrupted:
                    if event is not None:
                        completed = (
                            self.store.latest_proposal_state(event.key) is not None
                        )
                    else:
                        assert start is not None
                        result = self.weekly.pending(start)
                        completed = result is not None and result[
                            0
                        ] != retry.payload.get("previous_draft_id")
                        if not completed:
                            result = None
                    kind = None if completed else "interrupted"
                elif event is not None:
                    self._scheduled(event, propagate_model_failure=True)
                else:
                    assert start is not None
                    result = self.create_weekly_draft(
                        start,
                        retry.payload["fixed"],
                        excluded=retry.payload["excluded"],
                        today=today,
                    )
            except ModelCallError as exc:
                kind = exc.kind
            except Exception:  # noqa: BLE001 — do not log exceptions from a consumed retry.
                kind = "other"

        notice = self.model_failure_notice(event) if kind else ""
        with self.store.transaction(write=True) as db:
            if not self.model_retries.finish(db, retry, kind, expired=expired):
                return None
            if start is not None:
                self.weekly.finish_model_retry(
                    db, start.isoformat(), ok=not (kind or expired)
                )
            if notice:
                self.weekly.queue_model_failure(db, retry.key, notice)
                if self.kakao:
                    self.kakao.queue_model_failure(
                        db, retry.key, notice, self.retry_clock()
                    )
        return result

    def model_failure_notice(self, event: MealEvent | None) -> str:
        if event is None:
            return WEEKLY_FAILURE_NOTICE
        planned = self.weekly.meal_for(event.meal_date, event.meal)
        label = "아침" if event.meal == "breakfast" else "저녁"
        notice = f"{event.scheduled_at.astimezone(KST):%H:%M} [{label}] 제안을 못 만들었어요."
        if planned and planned.menu:
            menu = " ".join(planned.menu.split())
            notice += f" 계획 메뉴: [{label}] {menu}"
        return notice

    def weekly_text(self, message_id: int, text: str, now: datetime) -> str | None:
        today = now.date()
        content = text.strip()
        if match := re.fullmatch(r"주간 (계획|장보기) 승인 (\d{1,9})", content):
            kind, draft = match.groups()
            approved = (
                self.weekly.approve_plan(
                    int(draft), today=today, kakao=self.kakao, approved_at=now
                )
                if kind == "계획"
                else self.weekly.approve_shopping(int(draft), today=today)
            )
            if approved:
                return (
                    "주간 식단을 승인했어요."
                    if kind == "계획"
                    else "장보기 목록에 담았어요."
                )
            return "이미 처리했거나 더 이상 유효하지 않은 초안이에요."
        if content == "주간 확정 없음":
            if self.weekly.record_fixed_reply(now, {}, {}):
                return "이미 정한 끼니 없이 주간 초안을 만들게요."
            return "응답을 기다리는 주간 질문이 없어요."
        if content.startswith("주간 확정:"):
            start = today + timedelta(days=1)
            fixed: dict[str, str] = {}
            excluded: dict[str, str] = {}
            for fragment in re.split(
                r"[,\n]", content.removeprefix("주간 확정:").strip()
            ):
                request = parse_weekly_change(fragment.strip(), today)
                if (
                    request is None
                    or request.kind == "bread"
                    or not start <= request.day <= start + timedelta(days=6)
                ):
                    return "다음 주 끼니를 날짜 또는 요일과 함께 적어 주세요."
                key = f"{request.day}:{request.meal}"
                if request.menu:
                    fixed[key] = request.menu
                elif request.kind == "away":
                    excluded[key] = "외식 일정"
            if self.weekly.record_fixed_reply(now, fixed, excluded):
                return "이미 정한 끼니 그대로 주간 초안을 만들게요."
            return "응답을 기다리는 주간 질문이 없어요."
        try:
            request = parse_weekly_change(content, today)
            if request is None:
                return None
            if today.weekday() == 6 and today < request.day <= today + timedelta(
                days=7
            ):
                key = f"{request.day}:{request.meal}"
                existing = self.weekly.meal_for(request.day, request.meal)
                fixed = {key: request.menu} if request.menu is not None else {}
                excluded = {key: "외식 일정"} if request.kind == "away" else {}
                compatible = existing is None or (
                    existing.menu == request.menu
                    if fixed
                    else existing.skip_reason == "외식 일정"
                )
                if (
                    compatible
                    and (fixed or excluded)
                    and self.weekly.record_fixed_reply(now, fixed, excluded)
                ):
                    return "이미 정한 끼니 그대로 주간 초안을 만들게요."
            pending = self.weekly.pending_for(request.day)
            plan = pending[1] if pending else self.weekly.plan_for(request.day)
            if plan is None:
                return None
            context = self.weekly.context(plan.start)
            # Re-read after taking the revision snapshot; a change after this is rejected on save.
            pending = self.weekly.pending_for(request.day)
            current = pending[1] if pending else self.weekly.plan_for(request.day)
            if current is None or current.start != plan.start:
                return "바꿀 수 있는 주간 계획을 찾지 못했어요."
            previous_inventory = pending[2] if pending else []
            known = [*context.approved]
            if self.board:
                known.extend(self.board.inventory(plan.start))
            pantry = self.store.household_updates().pantry(self.household().pantry)
            before = weekly_pantry(
                pantry, today=today, confirmed_inventory=[*known, *previous_inventory]
            )
            change = propose_weekly_change(
                current,
                content,
                today,
                before.available,
            )
            if change is None:
                return None
            added = list(
                dict.fromkeys([*previous_inventory, *change.confirmed_inventory])
            )
            after = weekly_pantry(
                pantry, today=today, confirmed_inventory=[*known, *added]
            )
            collect = board_needs if self.board else weekly_needs
            needs, confirm_needs = after.split_needs(collect(change.plan, []))
            previous_needs, _ = before.split_needs(collect(current, []))
            change.trace["shopping_dates"] = shopping_changes(previous_needs, needs)
            self.weekly.save_draft(
                change.plan,
                needs,
                context.revision,
                expected_pending=pending[0] if pending else None,
                source_message=message_id,
                trace=change.trace,
                added_inventory=added,
                confirm_needs=confirm_needs,
            )
            return "바뀐 끼니와 장보기 날짜를 확인해 주세요."
        except (WeeklyChangeError, WeeklyStateChanged) as exc:
            return str(exc)
        except (OSError, ValueError):
            return "장보기 판단에 필요한 로컬 재고 설정을 읽지 못했어요."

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
        if self.weekly.meal_for(event.meal_date, event.meal) is not None:
            raise ProposalUnavailable("바꿀 날짜와 끼니, 메뉴를 글로 알려 주세요.")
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
        if (event := self.store.menu_message_event(reference_id)) is not None and (
            self.weekly.meal_for(event.meal_date, event.meal) is not None
        ):
            raise ProposalUnavailable("날짜와 끼니를 포함해 바꿀 메뉴를 알려 주세요.")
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
        propagate_model_failure: bool = False,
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
        except Exception as exc:
            if propagate_model_failure:
                if isinstance(exc, ModelCallError):
                    raise
                if isinstance(exc, DecisionError):
                    raise ModelCallError("other") from None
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
