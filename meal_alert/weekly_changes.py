"""Turn a short household update into a candidate weekly plan."""

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Literal

from pydantic import ValidationError

from .domain import MealProposal, Need, normalized
from .household_updates import FOOD, WEEKDAYS
from .weekly_plan import PlannedMeal, WeeklyPlan, weekly_needs

ChangeKind = Literal["bread", "away", "fixed"]
MealSlot = Literal["breakfast", "dinner"]

BREAD = re.compile(r"빵(?:을)?\s*사\s*(?:왔어(?:요)?|왔다|왔습니다)")
DATED_MEAL = re.compile(
    r"(?:(?P<day>오늘|내일|모레|[월화수목금토일]요일|\d{4}-\d{2}-\d{2})\s*)?"
    r"(?P<meal>아침|저녁)(?:에는|엔|에|은|는)?\s+(?P<choice>.+)"
)
AWAY = re.compile(r"(?:외식|밖에서\s*먹)(?:할게요|해요|해|합니다|어요|어|습니다)?")
MENU = re.compile(
    rf"(?P<menu>{FOOD})(?:\s*(?:으로|로)?\s*(?:정했어요|정했어|먹을 거예요))?"
)
AMBIGUOUS = re.compile(
    r"[?？\n\r;,]|아니면|그리고|혹시|같아|외식\s*(?:안|못|아니|취소)|(?:이라면|없으면|있으면)"
)
CHANGE_REASONS = {
    "bread": "빵 구매로 다음 날 아침을 바꿨어요.",
    "away": "외식하는 끼니의 제안을 쉬어요.",
    "fixed": "이미 정한 메뉴를 그대로 넣었어요.",
}
SILENCE = {"away": "외식 일정", "fixed": "이미 정한 끼니"}


class WeeklyChangeError(ValueError):
    """The requested change does not fit the approved plan."""


@dataclass(frozen=True)
class WeeklyChange:
    plan: WeeklyPlan
    trace: dict[str, Any]
    confirmed_inventory: list[str]
    deferred: MealProposal | None


@dataclass(frozen=True)
class RequestedChange:
    day: date
    meal: MealSlot
    kind: ChangeKind
    menu: str | None = None


def requested_day(value: str, today: date) -> date:
    offsets = {"오늘": 0, "내일": 1, "모레": 2}
    if value in offsets:
        return today + timedelta(days=offsets[value])
    if value.endswith("요일"):
        offset = (WEEKDAYS.index(value[0]) - today.weekday()) % 7
        return today + timedelta(days=offset)
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise WeeklyChangeError("끼니 날짜를 확인해 주세요.") from None


def parse_weekly_change(text: str, today: date) -> RequestedChange | None:
    text = text.strip().rstrip(".!。！").strip()
    if len(text) > 120 or AMBIGUOUS.search(text):
        return None
    if BREAD.fullmatch(text):
        return RequestedChange(today + timedelta(days=1), "breakfast", "bread")
    match = DATED_MEAL.fullmatch(text)
    if match is None:
        return None
    meal: MealSlot = "breakfast" if match["meal"] == "아침" else "dinner"
    choice = match["choice"]
    if AWAY.fullmatch(choice):
        return RequestedChange(
            requested_day(match["day"] or "오늘", today), meal, "away"
        )
    if match["day"] and (menu := MENU.fullmatch(choice)):
        return RequestedChange(
            requested_day(match["day"], today), meal, "fixed", menu["menu"].strip()
        )
    return None


def bread_meal() -> MealProposal:
    return MealProposal(
        menu="빵 세트",
        reason="이미 사 둔 빵으로 바로 준비해요.",
        minutes=2,
        steps=["빵, 바나나, 우유를 차려요."],
        ingredients=["빵", "바나나", "우유"],
    )


def shopping_changes(previous: list[Need], updated: list[Need]) -> list[dict[str, Any]]:
    before = {normalized(item.name): item for item in previous}
    after = {normalized(item.name): item for item in updated}
    changes = []
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        from_date = old.needed_on.isoformat() if old else None
        to_date = new.needed_on.isoformat() if new else None
        if from_date != to_date:
            item = new or old
            assert item is not None
            changes.append({"item": item.name, "before": from_date, "after": to_date})
    return changes


def relocation_slot(
    plan: WeeklyPlan, source: PlannedMeal, after: date
) -> PlannedMeal | None:
    recipe = source.proposal
    assert recipe is not None
    return next(
        (
            row
            for row in sorted(plan.meals, key=lambda meal: meal.day)
            if row.day > after
            and row.day != source.day
            and row.meal == source.meal
            and row.proposal is not None
            and (
                row.meal != "breakfast"
                or row.day.weekday() >= 5
                or recipe.minutes <= 10
            )
        ),
        None,
    )


def propose_weekly_change(
    plan: WeeklyPlan, text: str, today: date, approved: list[str]
) -> WeeklyChange | None:
    request = parse_weekly_change(text, today)
    if request is None:
        return None
    source = plan.meal_for(request.day, request.meal)
    if request.day < today or source is None:
        raise WeeklyChangeError("바꿀 수 있는 주간 계획에서 끼니를 찾지 못했어요.")
    if source.fixed_menu is not None or source.skip_reason is not None:
        raise WeeklyChangeError("이미 정한 끼니는 그대로 뒀어요.")

    replacement = source.model_copy(
        update={
            "proposal": bread_meal() if request.kind == "bread" else None,
            "fixed_menu": request.menu,
            "skip_reason": SILENCE["away"] if request.kind == "away" else None,
        }
    )
    changed = {source.key: replacement}
    destination = None
    recipe = source.proposal
    deferred = None
    if recipe is not None and normalized(recipe.menu) != normalized(request.menu or ""):
        destination = relocation_slot(
            plan, source, today if request.kind == "away" else source.day
        )
        if destination is None:
            deferred = recipe
        else:
            changed[destination.key] = destination.model_copy(
                update={"proposal": recipe}
            )
            deferred = destination.proposal

    payload = plan.model_dump()
    payload["meals"] = [changed.get(meal.key, meal).model_dump() for meal in plan.meals]
    try:
        candidate = WeeklyPlan.model_validate(payload)
    except ValidationError:
        raise WeeklyChangeError("끼니 변경을 안전하게 적용할 수 없어요.") from None
    inventory = ["빵"] if request.kind == "bread" else []
    trace = {
        "kind": request.kind,
        "reason": CHANGE_REASONS[request.kind],
        "changed_meals": list(changed),
        "relocated_to": destination.key if destination else None,
        "shopping_dates": shopping_changes(
            weekly_needs(plan, approved),
            weekly_needs(candidate, [*approved, *inventory]),
        ),
        "silence_reason": SILENCE.get(request.kind),
        "deferred_ingredients": deferred.ingredients if deferred else [],
        "defer_reason": "밀려난 메뉴를 다음 계획 후보로 넘겨요." if deferred else None,
    }
    return WeeklyChange(candidate, trace, inventory, deferred)
