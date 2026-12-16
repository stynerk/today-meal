"""Render weekly menus and purchases from stored plans for delivery channels."""

import re
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal

from .board_shopping import shopping_name
from .domain import Need, normalized
from .recipe_links import recipe_url
from .weekly_plan import PlannedMeal, WeeklyPlan

WEEKDAYS = "월화수목금토일"
MEAL_LABELS = {"breakfast": "아침", "dinner": "저녁"}
NUMBER_WITH_UNIT = re.compile(r"(\d+(?:\.\d+)?)\s*([a-zA-Z가-힣]+)")


def date_heading(day: date) -> str:
    return f"{day:%m-%d}({WEEKDAYS[day.weekday()]})"


def meal_display_name(meal: PlannedMeal) -> str:
    if meal.menu:
        return meal.menu
    return "확정 (메뉴 미기록)" if meal.skip_reason == "이미 정한 끼니" else "건너뜀"


def plan_days(plan: WeeklyPlan) -> list[tuple[date, list[PlannedMeal]]]:
    days = []
    for offset in range(7):
        day = plan.start + timedelta(days=offset)
        meals = [meal for kind in MEAL_LABELS if (meal := plan.meal_for(day, kind))]
        days.append((day, meals))
    return days


def shopping_by_meal(
    plan: WeeklyPlan,
    needs: Sequence[Need],
) -> dict[str, list[Need]]:
    indexed = {}
    for need in sorted(needs, key=lambda item: item.needed_on):
        indexed.setdefault(normalized(shopping_name(need.name)), need)
    groups: dict[str, list[Need]] = {}
    attributed: set[str] = set()
    for _, meals in plan_days(plan):
        for meal in meals:
            if meal.skip_reason:
                continue
            linked: dict[str, Need] = {}
            ingredients = meal.proposal.ingredients if meal.proposal else []
            for name in (*ingredients, *meal.backup):
                key = normalized(shopping_name(name))
                candidate = indexed.get(key)
                if candidate is None or key in linked:
                    continue
                amount = meal.ingredient_quantity(name)
                if (
                    amount is None
                    and key not in attributed
                    and candidate.needed_on == meal.day
                ):
                    amount = candidate.quantity
                linked[key] = candidate.model_copy(update={"quantity": amount})
                attributed.add(key)
            if linked:
                groups[meal.key] = list(linked.values())
    return groups


def shopping_item_label(need: Need) -> str:
    return f"{need.name} {need.quantity or '(양 확인 필요)'}"


def purchase_total(need: Need, per_meal: Sequence[Need]) -> Need:
    quantities = [item.quantity for item in per_meal]
    if not quantities:
        return need
    if any(amount is None for amount in quantities):
        return need.model_copy(update={"quantity": None})
    known = [amount for amount in quantities if amount is not None]
    parsed = [NUMBER_WITH_UNIT.fullmatch(amount) for amount in known]
    if all(parsed):
        pairs = [(Decimal(match[1]), match[2]) for match in parsed if match is not None]
        units = {unit for _, unit in pairs}
        if len(units) == 1:
            total = format(sum(amount for amount, _ in pairs), "f")
            if "." in total:
                total = total.rstrip("0").rstrip(".")
            return need.model_copy(update={"quantity": total + next(iter(units))})
    return need.model_copy(update={"quantity": " + ".join(known)})


def shopping_totals(needs: Sequence[Need], groups: dict[str, list[Need]]) -> list[Need]:
    used: dict[str, list[Need]] = {}
    for items in groups.values():
        for item in items:
            used.setdefault(normalized(shopping_name(item.name)), []).append(item)
    totals = {}
    for need in sorted(needs, key=lambda item: item.needed_on):
        key = normalized(shopping_name(need.name))
        if key not in totals:
            totals[key] = purchase_total(need, used.get(key, []))
    return list(totals.values())


def format_week_plan(draft_id: int, plan: WeeklyPlan, *, approved: bool = False) -> str:
    start, end = date_heading(plan.start), date_heading(plan.start + timedelta(days=6))
    state = "확정" if approved else "초안"
    blocks = [f"**주간 계획 {state} {draft_id} · {start} ~ {end}**"]
    for day, meals in plan_days(plan):
        rows = [f"**{date_heading(day)}**"]
        for meal in meals:
            label = f"[{MEAL_LABELS[meal.meal]}]"
            if meal.proposal:
                rows.append(
                    f"- {label} {meal.proposal.menu} · {meal.proposal.minutes}분"
                    f" · [레시피](<{recipe_url(meal.proposal.menu)}>)"
                )
            elif meal.fixed_menu:
                rows.append(
                    f"- {label} {meal.fixed_menu} · 확정 · [레시피](<{recipe_url(meal.fixed_menu)}>)"
                )
            else:
                rows.append(f"- {label} {meal_display_name(meal)}")
            if meal.backup:
                rows.append(f"  늦잠 세트 · {', '.join(meal.backup)}")
        blocks.append("\n".join(rows))
    return "\n\n".join(blocks)


def format_week_shopping(
    plan: WeeklyPlan,
    needs: Sequence[Need],
    confirm_needs: Sequence[Need] = (),
) -> str:
    heading = "**장보기 (메뉴별)**"
    blocks = [heading]
    if not needs:
        blocks[0] += "\n필요한 품목이 없어요."
    groups = shopping_by_meal(plan, needs)
    for day, meals in plan_days(plan):
        rows = []
        for meal in meals:
            candidates = groups.get(meal.key)
            if not candidates:
                continue
            label = f"[{MEAL_LABELS[meal.meal]}]"
            items = " · ".join(
                f"{shopping_item_label(item)} ({date_heading(item.needed_on)}까지)"
                for item in candidates
            )
            rows.append(
                f"- {date_heading(day)} {label} {meal.menu or '늦잠 세트'}: {items}"
            )
        if rows:
            blocks.append("\n".join(rows))
    summary = ", ".join(
        shopping_item_label(need) for need in shopping_totals(needs, groups)
    )
    blocks.append(f"**한 번에 살 목록**\n{summary or '없어요.'}")
    if confirm_needs:
        checks = "\n".join(
            f"- {item.name} · {date_heading(item.needed_on)}까지"
            for item in confirm_needs
        )
        blocks.append(f"**집에 있나요?**\n{checks}")
    return "\n\n".join(blocks)


def discord_weekly_parts(content: str, limit: int = 1900) -> list[str]:
    """Keep dates together when they fit, including for older queued notices."""
    blocks = content.split("\n\n")
    parts: list[str] = []
    chunk = ""
    for block in blocks:
        if not block:
            continue
        if chunk and discord_length(chunk) + 2 + discord_length(block) <= limit:
            chunk += "\n\n" + block
            continue
        if chunk:
            parts.append(chunk)
            chunk = ""
        if discord_length(block) <= limit:
            chunk = block
        else:
            parts.extend(split_long_discord_block(block, limit))
    if chunk:
        parts.append(chunk)
    return parts


def discord_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def split_long_discord_block(block: str, limit: int) -> list[str]:
    first, _, rest = block.partition("\n")
    if first.startswith("**") and first.endswith("**") and rest:
        prefix, text = first + "\n", rest
    elif match := re.match(r"- (\d{2}-\d{2}\([월화수목금토일]\))", first):
        prefix, text = f"**장보기 · {match[1]}**\n", block
    else:
        prefix, text = "", block
    capacity = limit - discord_length(prefix)
    parts = []
    while discord_length(text) > capacity:
        length = 0
        for ceiling, letter in enumerate(text):
            length += 2 if ord(letter) > 0xFFFF else 1
            if length > capacity:
                break
        boundary = max(
            text.rfind("\n", 0, ceiling + 1),
            text.rfind(" · ", 0, ceiling + 1),
            text.rfind(", ", 0, ceiling + 1),
        )
        boundary = boundary if boundary > 0 else ceiling
        if not boundary:
            raise ValueError("Discord 메시지 길이 한도가 너무 짧아요.")
        parts.append(prefix + text[:boundary])
        text = text[boundary:].lstrip("\n ·,")
    if text:
        parts.append(prefix + text)
    return parts
