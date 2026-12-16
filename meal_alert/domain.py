from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

KST = ZoneInfo("Asia/Seoul")
MealKind = Literal["dinner", "breakfast", "lunch"]
BREAKFAST_AT = time(7, 30)
DINNER_AT = time(17, 30)
BREAKFAST_PROPOSAL_AT = time(22)
MEAL_TIMES: dict[time, MealKind] = {
    DINNER_AT: "dinner",
    BREAKFAST_PROPOSAL_AT: "breakfast",
}
ShortText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)
]
Line = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=140, pattern=r"^[^\r\n]+$"
    ),
]
Step = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=160, pattern=r"^[^\r\n]+$"
    ),
]
DEFAULT_PANTRY_STAPLES = ("간장", "설탕", "참기름", "소금", "식용유", "쌀", "밥")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Pantry(StrictModel):
    confirmed: list[ShortText] = Field(default_factory=list)
    uncertain: list[ShortText] = Field(default_factory=list)
    freezer: list[ShortText] = Field(default_factory=list)
    staples: list[ShortText] = Field(
        default_factory=lambda: list(DEFAULT_PANTRY_STAPLES),
        exclude_if=lambda items: tuple(items) == DEFAULT_PANTRY_STAPLES,
    )
    confirmed_on: dict[ShortText, date] = Field(
        default_factory=dict, exclude_if=lambda dates: not dates
    )


class Need(StrictModel):
    name: ShortText
    needed_on: date
    quantity: ShortText | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class Skip(StrictModel):
    date: date
    meal: MealKind
    reason: Line


class Household(StrictModel):
    pantry: Pantry = Field(default_factory=Pantry)
    preferences: list[Line]
    upcoming_needs: list[Need] = Field(default_factory=list)
    skip_meals: list[Skip] = Field(default_factory=list)


class MealEvent(StrictModel):
    scheduled_at: datetime
    meal: MealKind
    meal_date: date

    @property
    def key(self) -> str:
        return f"{self.meal_date}:{self.meal}"

    @classmethod
    def matching(cls, when: datetime) -> "MealEvent | None":
        local = kst_minute(when)
        meal = MEAL_TIMES.get(local.time())
        if meal is None:
            return None
        meal_date = local.date() + timedelta(days=meal == "breakfast")
        return cls(scheduled_at=local, meal=meal, meal_date=meal_date)

    @classmethod
    def breakfast_for(cls, meal_date: date) -> "MealEvent":
        return cls(
            scheduled_at=datetime.combine(
                meal_date - timedelta(days=1), BREAKFAST_PROPOSAL_AT, KST
            ),
            meal="breakfast",
            meal_date=meal_date,
        )

    def following(self) -> "MealEvent":
        after = self.scheduled_at.astimezone(KST)
        day = after.date()
        while True:
            for at in MEAL_TIMES:
                when = datetime.combine(day, at, KST)
                if when > after and (event := self.matching(when)) is not None:
                    return event
            day += timedelta(days=1)


def kst_minute(when: datetime) -> datetime:
    if when.utcoffset() is None:
        raise ValueError("시간대가 포함된 시각을 입력하세요.")
    return when.astimezone(KST).replace(second=0, microsecond=0)


def breakfast_reminder_at(when: datetime) -> datetime | None:
    local = kst_minute(when)
    return local if local.time() == BREAKFAST_AT else None


class MealProposal(StrictModel):
    menu: ShortText
    reason: Line
    minutes: int = Field(ge=1, le=180)
    steps: list[Step] = Field(min_length=1, max_length=5)
    ingredients: list[ShortText] = Field(min_length=1, max_length=8)
    ingredient_amounts: dict[ShortText, ShortText] = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
        description="레시피에 제시한 재료별 양. 분량이 빠진 재료는 비워 둔다.",
    )

    @model_validator(mode="after")
    def no_duplicate_ingredients(self) -> "MealProposal":
        ingredient_keys = {normalized(name) for name in self.ingredients}
        if len(ingredient_keys) != len(self.ingredients):
            raise ValueError("재료를 중복 입력할 수 없습니다.")
        amount_keys = {normalized(name) for name in self.ingredient_amounts}
        if (
            len(amount_keys) != len(self.ingredient_amounts)
            or not amount_keys <= ingredient_keys
        ):
            raise ValueError("재료 양은 사용한 재료마다 한 번씩만 지정하세요.")
        return self


class MealRevision(MealProposal):
    preference: Line | None = Field(
        default=None,
        description="이번 답장에 명시된 지속적 식단 선호를 익명으로 요약한 한 줄",
    )
    preference_evidence: Line | None = Field(
        default=None,
        description="지속적인 선호라고 볼 수 있는 답장 속 정확한 짧은 인용",
    )


@dataclass(frozen=True)
class MealCorrection:
    text: str
    original: MealProposal


def normalized(text: str) -> str:
    return "".join(letter for letter in text.casefold() if letter.isalnum())
