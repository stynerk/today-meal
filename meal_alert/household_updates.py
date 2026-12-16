"""Conservative text-to-candidate routing for household changes."""

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

from .domain import MealEvent, Pantry, normalized

ChangeKind = Literal["planned", "recurring", "inventory"]
MEALS = {"아침": "breakfast", "점심": "lunch", "저녁": "dinner"}
WEEKDAYS = "월화수목금토일"
FOOD = r"[가-힣A-Za-z0-9][가-힣A-Za-z0-9 ()·-]{0,39}?"
FREQUENCY = r"매주|매번"
DISH_TOPIC = rf"(?:(?P<dish>{FOOD})(?:은|는)\s+)?"
REPEATED = r"(?P<day>[월화수목금토일])요일\s*(?P<meal>아침|점심|저녁)"
RECURRING_CANCEL = re.compile(
    rf"^(?:매주\s*)?{REPEATED}\s*(?:외식\s*)?(?:반복\s*)?일정(?:을|은)?\s*(?:해제|취소)(?:해\s*줘(?:요)?|해\s*주세요|할게요)?$"
)
RECURRING_ADD = re.compile(
    rf"^{DISH_TOPIC}(?:{FREQUENCY})\s*{REPEATED}(?:에는|엔|에|은|는)?\s*(?P<reason>.+)$"
)
RECURRING_MEAL_FIRST = re.compile(
    rf"^{DISH_TOPIC}{REPEATED}(?:에는|엔|에|은|는)?\s+(?:{FREQUENCY})\s*(?P<reason>.+)$"
)
PLANNED = re.compile(
    r"^(?:(?P<day>오늘|내일|모레|\d{4}-\d{2}-\d{2})\s*)?(?P<meal>아침|점심|저녁)(?:은|는|에)?\s+(?P<reason>.+)$"
)
AWAY = r"외식|밖에서\s*(?:먹|드)|나가서\s*(?:먹|드)"
SCHEDULE_REASON = re.compile(
    rf"(?:(?:{AWAY}).*|.+(?:정했어요|정했어|예정이에요|먹을\s*거예요|먹기로\s*했어요|패스해도\s*돼(?:요)?|건너뛰어도\s*돼(?:요)?))$"
)
ADD = re.compile(
    rf"^(?:지금(?:은)?\s+|집에\s+|냉장고에\s+)?(?P<item>{FOOD})(?:이|가)?\s+(?:있다|있어(?:요)?|있습니다|남았어요|남았어)$"
)
REMOVE = re.compile(
    rf"^(?P<item>{FOOD})(?:을|를)?\s+(?:다\s*먹었어(?:요)?|다\s*먹었다|재고에서\s*빼\s*줘(?:요)?|재고에서\s*빼\s*주세요)$"
)
UNSAFE_CONTEXT = re.compile(
    r"\?|？|\n|[;,]|이번\s*주|아마|같아|있으면|없으면|아니면|그리고|혹시|먹었으니"
)
ABSENT_AT_HOME = re.compile(
    r"집(?:에는|엔|에)\s*(?:그\s*(?:음식|국|메뉴)(?:이|가)\s*)?없(?:어(?:요)?|다|습니다|네(?:요)?|음)$"
)
SERVED_AT_MEAL = re.compile(
    r"(?<![가-힣])(?:주(?:시?는\s*(?:거라|거여서|것이라|곳이라)|기\s*때문에|셔서)|나오(?:는\s*(?:거라|거여서|것이라)|니까))"
)
NEGATIVE_SERVING = re.compile(r"(?:안|못)\s*(?:주|나오)|(?:주|나오)지\s*(?:않|못)")
CLARIFICATION = (
    "일정이나 재고로 기억할까요? 이 메시지에 ‘오늘 저녁 외식’, "
    "‘매주 일요일 점심 외식’, ‘유부초밥 키트 있어요’처럼 답장해 주세요."
)


@dataclass(frozen=True)
class HouseholdChange:
    kind: ChangeKind
    key: str
    label: str
    remove: bool = False
    reason: str = ""
    away_dish: str = ""


def _reason(text: str) -> bool:
    return (
        len(text) <= 140
        and not re.search(
            r"외식\s*(?:안|못)|밖에서\s*(?:안|못)|외식\s*(?:아니|취소)", text
        )
        and bool(SCHEDULE_REASON.fullmatch(text))
    )


def classify(text: str, today: date) -> HouseholdChange | None:
    text = text.strip().rstrip(".!。！").strip()
    if not text or len(text) > 200 or UNSAFE_CONTEXT.search(text):
        return None
    if match := RECURRING_CANCEL.fullmatch(text):
        day, meal = match["day"], match["meal"]
        return HouseholdChange(
            "recurring",
            f"{WEEKDAYS.index(day)}:{MEALS[meal]}",
            f"매주 {day}요일 {meal} 반복 일정을 해제할까요?",
            remove=True,
        )
    if match := RECURRING_ADD.fullmatch(text) or RECURRING_MEAL_FIRST.fullmatch(text):
        day, meal, reason = match["day"], match["meal"], match["reason"]
        dish = (match["dish"] or "").strip()
        absent = bool(dish and ABSENT_AT_HOME.search(reason))
        served = (
            absent
            and len(reason) <= 140
            and bool(SERVED_AT_MEAL.search(reason))
            and not NEGATIVE_SERVING.search(reason)
        )
        if _reason(reason) or served:
            away_dish = dish if re.search(AWAY, reason) or served else ""
            label = f"매주 {day}요일 {meal} 알림을 건너뛸까요? ({reason})"
            if away_dish and absent:
                label = (
                    f"매주 {day}요일 {meal} 알림을 건너뛰고 "
                    f"‘{away_dish}’ 재고가 집에 없다고 기록할까요?"
                )
            return HouseholdChange(
                "recurring",
                f"{WEEKDAYS.index(day)}:{MEALS[meal]}",
                label,
                reason=reason,
                away_dish=away_dish,
            )
    if (match := PLANNED.fullmatch(text)) and _reason(match["reason"]):
        day, meal, reason = match["day"] or "오늘", match["meal"], match["reason"]
        offsets = {"오늘": 0, "내일": 1, "모레": 2}
        try:
            target = (
                today + timedelta(days=offsets[day])
                if day in offsets
                else date.fromisoformat(day)
            )
        except ValueError:
            return None
        if target < today:
            return None
        return HouseholdChange(
            "planned",
            f"{target}:{MEALS[meal]}",
            f"{target} {meal} 알림을 건너뛸까요? ({reason})",
            reason=reason,
        )
    for pattern, remove in ((REMOVE, True), (ADD, False)):
        match = pattern.fullmatch(text)
        if match is not None:
            item = match["item"].strip()
            # Conjoined or conditional statements are outside the single-item grammar.
            if re.search(
                r"\s(?:하고|그리고|또는|및)\s|(?:이랑|랑|와|과)\s|밖에서|식당|가게|먹고|회사에|학교에|마트에|아침에|점심에|저녁에",
                item,
            ):
                return None
            verb = "뺄까요?" if remove else "추가할까요?"
            return HouseholdChange(
                "inventory",
                normalized(item),
                f"‘{item}’ 재고를 {verb}",
                remove=remove,
                reason=item,
            )
    return None


class HouseholdUpdates:
    def __init__(self, changes: list[HouseholdChange]):
        self.planned: dict[str, str] = {}
        self.recurring: dict[str, HouseholdChange] = {}
        self.inventory: dict[str, str | None] = {}
        self.away_dishes: list[str] = []
        for change in changes:
            if change.kind == "planned":
                self.planned[change.key] = change.reason
            elif change.kind == "recurring":
                if change.remove:
                    self.recurring.pop(change.key, None)
                else:
                    self.recurring[change.key] = change
            else:
                self.inventory[change.key] = None if change.remove else change.reason
            if change.away_dish:
                self.away_dishes.append(change.away_dish)
                if ABSENT_AT_HOME.search(change.reason):
                    self.inventory[normalized(change.away_dish)] = None

    def hold_reason(self, event: MealEvent) -> tuple[str, str] | None:
        if reason := self.planned.get(event.key):
            return "confirmed_planned_meal", reason
        if change := self.recurring.get(f"{event.meal_date.weekday()}:{event.meal}"):
            return "confirmed_recurring_meal", change.reason
        return None

    def pantry(self, base: Pantry) -> Pantry:
        return Pantry(
            confirmed=[
                name
                for name in base.confirmed
                if normalized(name) not in self.inventory
            ]
            + [name for name in self.inventory.values() if name is not None],
            uncertain=[
                name
                for name in base.uncertain
                if normalized(name) not in self.inventory
            ],
            freezer=[
                name for name in base.freezer if normalized(name) not in self.inventory
            ],
            staples=[
                name for name in base.staples if normalized(name) not in self.inventory
            ],
            confirmed_on={
                name: checked
                for name, checked in base.confirmed_on.items()
                if normalized(name) not in self.inventory
            },
        )

    def unavailable_away_dishes(self, pantry: Pantry) -> list[str]:
        present = {normalized(name) for name in pantry.confirmed + pantry.freezer}
        return list(
            dict.fromkeys(
                dish for dish in self.away_dishes if normalized(dish) not in present
            )
        )
