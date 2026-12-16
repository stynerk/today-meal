"""Map prepared ingredients to the groceries used on the shared board."""

import re
import unicodedata

from .domain import Need, normalized
from .weekly_plan import WeeklyPlan

EGG_FORMS = frozenset(
    (
        "계란",
        "달걀",
        "삶은계란",
        "삶은달걀",
        "반숙계란",
        "반숙달걀",
        "완숙계란",
        "완숙달걀",
    )
)
PREPARED = re.compile(r"^(?:삶은|데친|찐|구운|익힌|손질한|썬)\s+(.+)$")
FRESH_INGREDIENTS = {"감자", "고구마", "당근", "브로콜리", "양파", "시금치", "단호박"}


def shopping_name(name: str) -> str:
    cleaned = " ".join(unicodedata.normalize("NFKC", name).split())
    if normalized(cleaned) in EGG_FORMS:
        return "달걀"
    prepared = PREPARED.fullmatch(cleaned)
    return prepared[1] if prepared and prepared[1] in FRESH_INGREDIENTS else cleaned


def board_needs(plan: WeeklyPlan, approved: list[str]) -> list[Need]:
    known = {normalized(shopping_name(item)) for item in approved}
    needs: dict[str, Need] = {}
    for row in sorted(plan.meals, key=lambda meal: (meal.day, meal.meal)):
        if row.skip_reason:
            continue
        for ingredient in [
            *(row.proposal.ingredients if row.proposal else []),
            *row.backup,
        ]:
            name = shopping_name(ingredient)
            key = normalized(name)
            if key and key not in known:
                needs.setdefault(
                    key,
                    Need(
                        name=name,
                        needed_on=row.day,
                        quantity=row.ingredient_quantity(ingredient),
                    ),
                )
    return list(needs.values())
