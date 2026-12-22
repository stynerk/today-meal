"""Score synthetic inputs against the same decisions the meal alert app uses."""

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage

from .decision import ReplayModel
from .domain import KST, MealEvent, MealProposal, Need, normalized
from .replay_board import ReplayBoard
from .service import MealService, ProposalUnavailable
from .state import Store
from .weekly_approval import WeeklyTarget
from .weekly_plan import WeeklyPlan, _replay_draft, replay_weekly_model

Kind = Literal["weekly", "feedback", "alternate", "silence", "correction"]
CHECKS = {
    "weekly": "주간 계획",
    "feedback": "아이 반응",
    "alternate": "대안 메뉴",
    "silence": "침묵·보류",
    "correction": "정정·거절",
}


@dataclass(frozen=True)
class Case:
    id: str
    kind: Kind
    input: dict[str, Any]
    expected: dict[str, Any]

    @property
    def start(self) -> date:
        return date.fromisoformat(self.input["start"])

    def slot(self, field: str = "slot") -> tuple[date, str]:
        offset, _, meal = self.input[field].partition(":")
        return self.start + timedelta(days=int(offset)), meal


Checks = dict[str, bool]
ModelFactory = Callable[[], BaseChatModel]


def _call_model(tool: str, result: str, args: dict[str, Any]) -> BaseChatModel:
    return ReplayModel(
        responses=[
            AIMessage(
                content="", tool_calls=[{"name": tool, "args": {}, "id": "read"}]
            ),
            AIMessage(
                content="", tool_calls=[{"name": result, "args": args, "id": "result"}]
            ),
        ]
    )


def _allowed(plan: WeeklyPlan, blocked: list[str]) -> bool:
    names = {
        normalized(item)
        for meal in plan.meals
        for item in (
            meal.menu or "",
            *meal.backup,
            *(meal.proposal.ingredients if meal.proposal else []),
        )
    }
    return not any(normalized(item) in name for item in blocked for name in names)


def _mock_week(start: date, blocked: list[str]) -> BaseChatModel:
    draft = _replay_draft(start)
    alternatives = (
        "단호박",
        "고구마",
        "양배추",
        "사과",
        "배",
        "감자",
        "귀리",
        "두부",
        "바나나",
    )
    safe = next(
        name
        for name in alternatives
        if not any(normalized(item) in name for item in blocked)
    )
    for row in draft.meals:
        if row.proposal is None:
            continue
        if any(
            normalized(item) in normalized(value)
            for item in blocked
            for value in (row.proposal.menu, *row.proposal.ingredients)
        ):
            row.proposal = MealProposal(
                menu=f"{safe} 한 그릇",
                reason="가상 가족의 피할 재료 조건을 반영해요.",
                minutes=8,
                steps=[f"{safe}를 익혀서 차려요."],
                ingredients=[safe],
            )
        row.backup = [
            name
            for name in row.backup
            if not any(normalized(item) in normalized(name) for item in blocked)
        ]
    return _call_model(
        "read_week_context", "WeeklyDraft", draft.model_dump(mode="json")
    )


def _mock_alternate() -> BaseChatModel:
    proposal = MealProposal(
        menu="가상 단호박 달걀찜",
        reason="주간 메뉴에 없는 부드러운 한 끼예요.",
        minutes=8,
        steps=["단호박과 달걀을 함께 익혀요."],
        ingredients=["단호박", "달걀"],
    )
    return _call_model(
        "read_household", "MealProposal", proposal.model_dump(mode="json")
    )


def _event(day: date, meal: str) -> MealEvent:
    if meal == "breakfast":
        return MealEvent.breakfast_for(day)
    result = MealEvent.matching(datetime.combine(day, time(17, 30), KST))
    assert result is not None
    return result


def _delivered(store: Store, message_id: int) -> dict[str, Any] | None:
    delivery = store.take_delivery()
    if delivery is not None:
        store.finish_delivery(delivery, message_id)
    return delivery


def _read(store: Store, key: str, tool: str) -> bool:
    return any(
        row["event_key"] == key
        and row["action"] == "tool_called"
        and row["details"]["tool"] == tool
        for row in store.audit()
    )


def _weekly_checks(plan: WeeklyPlan, service: MealService) -> Checks:
    return {
        "14끼니": len(plan.meals) == 14,
        "평일 아침 10분": all(
            item.proposal is None or item.proposal.minutes <= 10
            for item in plan.meals
            if item.meal == "breakfast" and item.day.weekday() < 5
        ),
        "아침별 늦잠 세트": all(
            item.backup for item in plan.meals if item.meal == "breakfast"
        ),
        "주간 읽기 도구": _read(
            service.store, f"{plan.start}:week", "read_week_context"
        ),
    }


def _approved_seed(
    service: MealService,
    start: date,
    today: date,
    *,
    fixed: dict[str, str] | None = None,
    needs: list[Need] | None = None,
) -> tuple[int, WeeklyPlan]:
    draft, plan = service.create_weekly_draft(
        start, fixed, model=replay_weekly_model(start)
    )
    if needs is not None:
        draft = service.weekly.save_draft(
            plan, needs, service.weekly.context(start).revision, expected_pending=draft
        )
    if not service.weekly.approve_plan(draft, today=today):
        raise RuntimeError("가상 초기 계획 승인 실패")
    return draft, plan


def _weekly(case: Case, service: MealService) -> Checks:
    day, meal = case.slot("fixed_slot")
    _, plan = service.create_weekly_draft(
        case.start, {f"{day}:{meal}": case.input["fixed_menu"]}
    )
    target = plan.meal_for(day, meal)
    return {
        "14끼니": len(plan.meals) == case.expected["meal_count"],
        "평일 아침 10분": all(
            item.proposal is None
            or item.proposal.minutes <= case.expected["weekday_breakfast_max_minutes"]
            for item in plan.meals
            if item.meal == "breakfast" and item.day.weekday() < 5
        ),
        "아침별 늦잠 세트": sum(
            item.meal == "breakfast" and bool(item.backup) for item in plan.meals
        )
        == case.expected["breakfast_backups"],
        "주간 읽기 도구": _read(
            service.store, f"{plan.start}:week", "read_week_context"
        )
        == case.expected["read_week_context"],
        "확정 끼니 유지": target is not None
        and target.fixed_menu == case.expected["fixed_menu"],
        "제외 재료·메뉴 회피": _allowed(plan, case.expected["avoid"]),
    }


def _feedback(case: Case, service: MealService, board: ReplayBoard) -> Checks:
    before = case.start - timedelta(days=7)
    disliked = case.input["disliked_menu"]
    slot = f"{before}:dinner"
    _approved_seed(service, before, before, fixed={slot: disliked})
    assert service.board is not None
    tick = datetime.combine(before, time(18), KST)
    service.board.poll(tick)
    board.rows[slot] = replace(
        board.rows[slot], reactions={case.input["child"]: "안 먹음"}
    )
    service.board.poll(tick + timedelta(minutes=5))
    recorded = f"{disliked} · {case.input['child']} 안 먹음" in service.board.feedback(
        case.start
    )
    _, plan = service.create_weekly_draft(case.start)
    avoided = not any(
        normalized(disliked) in normalized(row.menu or "") for row in plan.meals
    )
    return {
        **_weekly_checks(plan, service),
        "반응 읽기": recorded,
        "안 먹은 메뉴 회피": avoided == case.expected["avoids_menu"],
    }


def _alternate(case: Case, service: MealService, board: ReplayBoard) -> Checks:
    day, meal = case.slot()
    event = _event(day, meal)
    _, before = _approved_seed(service, case.start, case.start)
    assert service.board is not None
    service.board.poll(event.scheduled_at)
    board_before = dict(board.rows)
    shopping = service.store.shopping()
    if (
        not service.scheduled(event)
        or (original := _delivered(service.store, 10)) is None
    ):
        return {"원안 카드": False}
    try:
        service.action("alternate", original["proposal_id"], 10)
    except ProposalUnavailable:
        return {
            "대안 카드": False,
            "재고 읽기 도구": _read(service.store, event.key, "read_household"),
        }
    alternate = _delivered(service.store, 11)
    if alternate is None:
        return {"대안 카드": False}
    kept = service.weekly.plan_for(day) == before and board.rows == board_before
    new = normalized(alternate["payload"]["menu"])
    excluded = {normalized(row.menu or "") for row in before.meals}
    accepted = service.action("accept", alternate["proposal_id"], 11)
    plan = service.weekly.plan_for(day)
    service.board.poll(event.scheduled_at + timedelta(minutes=5))
    target_only = bool(
        accepted
        and plan is not None
        and [
            row.key
            for row, old in zip(plan.meals, before.meals, strict=True)
            if row != old
        ]
        == [event.key]
        and [key for key in board_before if board.rows.get(key) != board_before[key]]
        == [event.key]
        and service.store.shopping() == shopping
    )
    return {
        "대안 카드": True,
        "같은 주·직전 메뉴 제외": new not in excluded,
        "승인 전 원안 유지": kept,
        "재고 읽기 도구": _read(service.store, event.key, "read_household"),
        "승인 후 한 끼만 변경": target_only == case.expected["accepted_only_target"],
    }


def _silence(case: Case, service: MealService, board: ReplayBoard) -> Checks:
    day, meal = case.slot()
    event = _event(day, meal)
    scenario = case.input["scenario"]
    fixed = {event.key: "가상 고구마 식사"} if scenario == "fixed" else None
    _, before = _approved_seed(service, case.start, case.start, fixed=fixed)
    assert service.board is not None
    tick = event.scheduled_at - timedelta(minutes=5)
    service.board.poll(tick)
    if scenario in {"assigned", "away"}:
        board.rows[event.key] = replace(
            board.rows[event.key],
            **({"owner": "배우자"} if scenario == "assigned" else {"status": "외식"}),
        )
        service.board.poll(event.scheduled_at)
    if scenario == "skipped":
        if meal != "breakfast" or not service.scheduled(event):
            return {"아침 원안 카드": False}
        proposal = _delivered(service.store, 10)
        if proposal is None or not service.action("skip", proposal["proposal_id"], 10):
            return {"사용자 거절": False}
        queued = service.queue_breakfast_reminder(
            datetime.combine(day, time(7, 30), KST)
        )
    else:
        queued = service.scheduled(event)
    return {
        "발송 여부": bool(queued or service.store.take_delivery() is not None)
        == case.expected["delivery"],
        "보류 근거 기록": any(row["action"] == "held" for row in service.store.audit()),
        "원안 유지": service.weekly.plan_for(day) == before,
    }


def _correction(case: Case, service: MealService) -> Checks:
    day, meal = case.slot()
    scenario = case.input["scenario"]
    now = datetime.combine(case.start, time(8), KST)
    ingredient = case.input.get("ingredient")
    remaining_need = "가상 양배추"
    needs = [
        Need(name=name, needed_on=day) for name in [ingredient, remaining_need] if name
    ]
    draft, before = _approved_seed(service, case.start, case.start, needs=needs)
    original = before.meal_for(day, meal)
    assert original is not None
    label = "아침" if meal == "breakfast" else "저녁"
    if scenario == "shopping-remove":
        service.weekly_edit(
            10, f"빼기: {ingredient}", now, WeeklyTarget(draft, "shopping")
        )
    elif scenario == "away":
        service.weekly_text(10, f"{day} {label} 외식", now)
    else:
        pending_draft = service.weekly.save_draft(
            before, [], service.weekly.context(case.start).revision
        )
        service.weekly_edit(
            10,
            f"{day} {label} {case.input['menu']}",
            now,
            WeeklyTarget(pending_draft, "plan"),
        )
    pending = service.weekly.pending_for(day)
    if pending is None:
        return {"정정 초안 생성": False}
    revised_id, preview, _ = pending
    unchanged = service.weekly.plan_for(day) == before
    applied = service.weekly.approve_plan(revised_id, today=case.start)
    target = preview.meal_for(day, meal)
    if scenario == "shopping-remove":
        purchased = service.weekly.approve_shopping(revised_id, today=case.start)
        items = {row["name"] for row in service.store.shopping()}
        correct = (
            purchased
            and ingredient not in items
            and remaining_need in items
            and preview == before
        )
    elif scenario == "away":
        relocated = preview.meal_for(day + timedelta(days=1), meal)
        correct = (
            target is not None
            and target.skip_reason == "외식 일정"
            and relocated is not None
            and relocated.menu == original.menu
            and not service.scheduled(_event(day, meal))
        )
    else:
        correct = target is not None and target.menu == case.input["menu"]
    return {
        "승인 전 원안 유지": unchanged,
        "정정·거절 적용": bool(applied and correct) == case.expected["applied"],
    }


def exercise(
    case: Case, directory: Path, live_factory: ModelFactory | None
) -> tuple[Checks, int]:
    """Use new local state per case and invoke Claude only at model decision boundaries."""
    household = directory / "household.json"
    household.write_text(
        json.dumps(
            {
                "preferences": case.input.get("preferences", []),
                "pantry": {"confirmed": case.input.get("pantry", [])},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    store = Store(directory / "eval.sqlite3")
    board = ReplayBoard()
    calls = 0

    def model(_event: MealEvent, alternate: bool) -> BaseChatModel:
        nonlocal calls
        calls += 1
        if case.kind in ("silence", "correction"):
            raise AssertionError("이 사례에는 모델이 필요 없어요.")
        if live_factory is not None:
            return live_factory()
        if alternate:
            return _mock_alternate()
        blocked = (
            case.expected["avoid"]
            if case.kind == "weekly"
            else [case.input["disliked_menu"]]
        )
        return _mock_week(case.start, blocked)

    service = MealService(
        store, household, model, mode="replay", weekly_mode=True, board=board
    )
    if case.kind == "weekly":
        checks = _weekly(case, service)
    elif case.kind == "feedback":
        checks = _feedback(case, service, board)
    elif case.kind == "alternate":
        checks = _alternate(case, service, board)
    elif case.kind == "silence":
        checks = _silence(case, service, board)
    else:
        checks = _correction(case, service)
    if case.kind in ("silence", "correction"):
        checks["모델 호출 0건"] = calls == 0
    return checks, calls
