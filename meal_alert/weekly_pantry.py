"""Classify the ingredients in a weekly plan against known household stock."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta

from .board_shopping import shopping_name
from .domain import Need, Pantry, normalized

MAX_CONFIRMED_AGE = timedelta(days=7)


def _stock_items(names: Iterable[str]) -> dict[str, str]:
    items: dict[str, str] = {}
    for raw in names:
        name = shopping_name(raw)
        if key := normalized(name):
            items.setdefault(key, name)
    return items


@dataclass(frozen=True)
class WeeklyPantry:
    available: list[str]
    uncertain: list[str]

    def split_needs(self, needs: Iterable[Need]) -> tuple[list[Need], list[Need]]:
        available = _stock_items(self.available)
        uncertain = _stock_items(self.uncertain)
        buy = []
        ask = []
        for need in needs:
            key = normalized(shopping_name(need.name))
            if key in available:
                continue
            (ask if key in uncertain else buy).append(need)
        return buy, ask


def weekly_pantry(
    pantry: Pantry, *, today: date, confirmed_inventory: Iterable[str] = ()
) -> WeeklyPantry:
    available = _stock_items((*pantry.confirmed, *pantry.freezer, *pantry.staples))
    uncertain = _stock_items(pantry.uncertain)
    last_seen: dict[str, date] = {}
    for name, checked in pantry.confirmed_on.items():
        key = normalized(shopping_name(name))
        last_seen[key] = max(checked, last_seen.get(key, checked))
    for key, name in available.items():
        checked = last_seen.get(key)
        if (
            checked is not None
            and not timedelta(0) <= today - checked <= MAX_CONFIRMED_AGE
        ):
            uncertain.setdefault(key, name)

    # An explicit uncertainty overrides assumed stock. Approved purchases and
    # current confirmations have stronger evidence than the stored estimate.
    current = _stock_items(confirmed_inventory)
    available = {key: name for key, name in available.items() if key not in uncertain}
    available.update(current)
    return WeeklyPantry(
        available=list(available.values()),
        uncertain=[name for key, name in uncertain.items() if key not in current],
    )
