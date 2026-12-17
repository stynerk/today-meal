"""Build Kakao list-template arguments with optional recipe images."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from queue import Empty, Queue
from threading import BoundedSemaphore, Thread
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import build_opener

from .notion_board import NoRedirect

WEEKDAYS = ("월요일", "화요일", "수요일", "목요일", "금요일", "토요일", "일요일")
SLOTS = 3
IMAGE_SECONDS = 5.0
IMAGE_READ_BYTES = 128 * 1024
# Slow servers cannot occupy the delivery loop or create unlimited lookup workers.
_IMAGE_WORKERS = BoundedSemaphore(2)
RecipeImage = Callable[[str, float], str]


@dataclass(frozen=True)
class CardMeal:
    title: str
    recipe: str


@dataclass(frozen=True)
class KakaoCard:
    day: str
    meals: tuple[CardMeal, ...]

    def arguments(self, board: str, image_for: RecipeImage) -> dict[str, str]:
        day = date.fromisoformat(self.day)
        weekday = WEEKDAYS[day.weekday()]
        args = {"header": f"{day:%m/%d} {weekday} 식단", "board": board}
        deadline = monotonic() + IMAGE_SECONDS
        for index in range(SLOTS):
            meal = self.meals[index] if index < len(self.meals) else None
            number = index + 1
            remaining = deadline - monotonic()
            image = ""
            if meal and meal.recipe and remaining > 0:
                try:
                    image = image_for(meal.recipe, remaining)
                except (OSError, ValueError):
                    pass
            args.update(
                {
                    f"title{number}": meal.title if meal else "",
                    f"desc{number}": f"{day:%m/%d} | {weekday}" if meal else "",
                    f"img{number}": image,
                    f"link{number}": meal.recipe if meal else "",
                }
            )
        return args


class _OpenGraphImage(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.image = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "meta" and not self.image:
            values = dict(attrs)
            if (values.get("property") or "").lower() == "og:image":
                self.image = values.get("content") or ""


def _direct_recipe(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and parsed.netloc == "www.10000recipe.com"
            and re.fullmatch(r"/recipe/[0-9]+/?", parsed.path) is not None
        )
    except ValueError:
        return False


def _recipe_image_url(value: str) -> str:
    if not value or any(character.isspace() for character in value):
        return ""
    try:
        image = urlsplit(value)
    except ValueError:
        return ""
    if image.scheme == "https" and (
        image.netloc == "www.10000recipe.com"
        or re.fullmatch(r"recipe[0-9]+\.ezmember\.co\.kr", image.netloc)
    ):
        return value
    return ""


def _read_recipe(url: str, timeout: float) -> bytes:
    with build_opener(NoRedirect()).open(url, timeout=timeout) as response:
        return response.read(IMAGE_READ_BYTES)


def recipe_image(
    url: str,
    timeout: float,
    *,
    read: Callable[[str, float], bytes] = _read_recipe,
) -> str:
    # The recipe search is useful as a link, but never a source for an image.
    timeout = min(timeout, IMAGE_SECONDS)
    if timeout <= 0 or not _direct_recipe(url) or not _IMAGE_WORKERS.acquire(False):
        return ""
    completed: Queue[str] = Queue(maxsize=1)

    def lookup() -> None:
        image = ""
        try:
            parser = _OpenGraphImage()
            parser.feed(read(url, timeout).decode("utf-8", errors="replace"))
            image = _recipe_image_url(parser.image)
        except (OSError, ValueError):
            pass
        finally:
            _IMAGE_WORKERS.release()
            completed.put(image)

    worker = Thread(target=lookup, daemon=True)
    try:
        worker.start()
    except RuntimeError:
        _IMAGE_WORKERS.release()
        return ""
    try:
        return completed.get(timeout=timeout)
    except Empty:
        return ""
