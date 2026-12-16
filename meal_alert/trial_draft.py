"""Render a shareable meal trial draft from a local audit database."""

import json
import re
import sqlite3
import stat
import unicodedata
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

MEALS = {"breakfast": "아침", "lunch": "점심", "dinner": "저녁"}
TABLE_HEADER = "| 끼니 | 비서의 판단 | 사용자 반응 | 배운 것 |\n|---|---|---|---|"
REDACTED_MENU = "메뉴 이름 가림"
IDENTIFYING_TEXT = re.compile(
    r"@|://|www\.|\b[\w.-]+\.(?:com|net|org|gg|io|kr|me|dev)\b"
    r"|(?a:\b(?:[H][J]|[T]ony|[C]ap|[R]eed|[s]tynerk)\b)",
    re.IGNORECASE,
)
TABLE_DELIMITERS = str.maketrans({char: " " for char in '|<>[]{}\\&\x60*~"“”'})
SILENCE_REASONS = {
    "board": "공유 보드의 담당 또는 외식",
    "confirmed_planned_meal": "이미 정한 끼니",
    "confirmed_recurring_meal": "반복 일정",
    "skip_meals": "이미 정한 끼니",
    "schedule": "알림 대상 아님",
}
SHOPPING_RESPONSES = {"shopping_approved": "승인", "shopping_declined": "거절"}


@dataclass
class TrialMeal:
    menus: dict[int, str] = field(default_factory=dict)
    delivered: list[int] = field(default_factory=list)
    response: str = "응답 없음"
    shopping: str = ""
    hold: str = ""
    reminder: str = ""


def compact(value: str) -> str:
    return "".join(
        char
        for char in unicodedata.normalize("NFKC", value).casefold()
        if char.isalnum()
    )


def public_menu(value: str, private_texts: set[str]) -> str:
    visible = "".join(
        " " if char.isspace() else char
        for char in unicodedata.normalize("NFKC", value)
        if char.isspace() or not unicodedata.category(char).startswith("C")
    )
    key = compact(visible)
    scrubbed = " ".join(visible.translate(TABLE_DELIMITERS).split())
    if (
        not key
        or not scrubbed
        or IDENTIFYING_TEXT.search(visible)
        or IDENTIFYING_TEXT.search(scrubbed)
        or sum(char.isdigit() for char in key) >= 4
        or any(
            private in key or (len(key) >= 4 and key in private)
            for private in private_texts
        )
    ):
        return REDACTED_MENU
    return scrubbed[:40].rstrip()


def private_values(action: str, details: dict[str, Any]) -> list[str]:
    values: list[str] = []
    if action in ("household_change_proposed", "household_clarification_requested"):
        values.append(details.get("input", ""))
    elif action == "text_reply_received":
        values.append(details.get("reply", ""))
    elif action == "tool_called" and details.get("tool") == "read_household":
        evidence = details.get("result")
        if isinstance(evidence, dict):
            preferences = evidence.get("preferences")
            if isinstance(preferences, list):
                values.extend(item for item in preferences if isinstance(item, str))
    return [value for value in values if isinstance(value, str)]


def record_outcome(
    meal: TrialMeal, action: str, details: dict[str, Any], *, reminder: bool
) -> None:
    proposal_id = details.get("proposal_id")
    if action == "proposal_prepared":
        proposal = details.get("proposal")
        if isinstance(proposal, dict) and isinstance(proposal_id, int):
            menu = proposal.get("menu")
            meal.menus[proposal_id] = menu if isinstance(menu, str) else ""
    elif action == "delivered":
        kind = details.get("kind")
        if reminder:
            meal.reminder = "아침 리마인드 발송"
        elif kind == "menu" and isinstance(proposal_id, int):
            meal.delivered.append(proposal_id)
            meal.response = "응답 없음"
            meal.hold = ""
        elif kind == "shopping":
            meal.shopping = "승인 대기"
    elif action == "menu_accepted":
        meal.response = "수정 후 채택" if len(meal.delivered) > 1 else "채택"
    elif action in ("text_reply_received", "alternate_requested"):
        meal.response = "수정 요청"
    elif action in SHOPPING_RESPONSES:
        meal.shopping = SHOPPING_RESPONSES[action]
    elif action == "held":
        source = details.get("source")
        if reminder:
            reason = details.get("reason")
            if reason == "전날 아침 제안에서 건너뛰기를 골랐어요.":
                meal.reminder = "리마인드 미발송(건너뛰기)"
            elif reason == "전날 22:00에 보낸 아침 제안이 없어요.":
                meal.reminder = "리마인드 미발송(전날 제안 없음)"
            else:
                meal.reminder = "리마인드 미발송"
        elif details.get("reason") in ("오늘은 안 해요", "내일은 안 해요"):
            meal.response = "건너뜀"
        elif isinstance(source, str) and source in SILENCE_REASONS:
            meal.hold = f"침묵({SILENCE_REASONS[source]})"
        elif source == "delivery_channel":
            meal.hold = "보류(발송 채널 문제)"
        elif details.get("kind") == "shopping":
            meal.shopping = "안내 미발송"
        elif details.get("kind") == "menu":
            meal.hold = "보류(제안 미발송)"
        else:
            meal.hold = "보류(판단 실패)"
    elif action == "correction_held":
        meal.hold = "보류(수정안 미확정)"


def render_row(label: str, meal: TrialMeal, private_texts: set[str]) -> str:
    decisions = []
    for index, proposal_id in enumerate(dict.fromkeys(meal.delivered)):
        title = public_menu(meal.menus.get(proposal_id, ""), private_texts)
        decisions.append(f"{'수정 제안' if index else '제안'}: {title}")
    decisions.extend(part for part in (meal.hold, meal.reminder) if part)
    if meal.shopping:
        decisions.append(f"장보기: {meal.shopping}")
    judgment = " · ".join(decisions) or "제안 미발송"
    response = meal.response if meal.delivered else "—"
    return f"| {label} | {judgment} | {response} | |"


def trial_draft(path: Path, meal_date: date) -> str:
    try:
        path_mode = path.stat().st_mode
    except FileNotFoundError:
        return "기록 없음"
    if not stat.S_ISREG(path_mode):
        raise ValueError("Invalid trace database path")

    slots = {f"{meal_date}:{kind}": kind for kind in MEALS}
    reminder_key = f"{meal_date}:breakfast-reminder"
    slots[reminder_key] = "breakfast"
    meals: dict[str, TrialMeal] = {}
    private_texts: set[str] = set()
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        rows = db.execute(
            """
            SELECT event_key, action, details FROM trace
            WHERE event_key IN (?, ?, ?, ?)
               OR action IN ('text_reply_received', 'household_change_proposed',
                             'household_clarification_requested')
            ORDER BY id
            """,
            tuple(slots),
        )
        for event_key, action, data in rows:
            details = json.loads(data)
            if not isinstance(details, dict):
                raise TypeError("Invalid trace details")
            for value in private_values(action, details):
                if len(key := compact(value)) >= 4:
                    private_texts.add(key)
            if event_key in slots:
                meal = meals.setdefault(slots[event_key], TrialMeal())
                record_outcome(
                    meal, action, details, reminder=event_key == reminder_key
                )

    if not meals:
        return "기록 없음"
    return "\n".join(
        [TABLE_HEADER]
        + [
            render_row(label, meals[kind], private_texts)
            for kind, label in MEALS.items()
            if kind in meals
        ]
    )
