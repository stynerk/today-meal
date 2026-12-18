"""Read and publish approved meals through the shared Notion data source."""

import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from threading import Lock
from time import monotonic, sleep
from typing import Any
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

from .domain import normalized
from .recipe_links import recipe_url
from .weekly_plan import PlannedMeal, WeeklyPlan

NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2025-09-03"
MEAL_LABELS = {"breakfast": "아침", "dinner": "저녁"}
MEAL_KEYS = {label: key for key, label in MEAL_LABELS.items()}
MEAL_PREFIX = re.compile(r"^(?:\s*\[(?:아침|저녁)\]\s*)+")
OWNER_LABELS = {"미정", "배우자", "H" + "J"}
STATUS_LABELS = {"계획", "확정", "변경", "외식"}
REACTION_LABELS = {"잘 먹음", "조금 먹음", "안 먹음"}
REQUEST_INTERVAL = 0.35
OPTIONAL_COLUMNS = {"레시피": "url", "살 재료": "rich_text"}
PRIVATE_REFERENCE = re.compile(
    r"@|https?\s*[:：]|www\.|\b(?:discord\.gg|discord(?:app)?\.com)\b|"
    r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|"
    r"\b[0-9a-f]{32}\b|(?:\d[\s.\-()]*){9,}|"
    r"(?:실명|이름)\s*[:：=]|(?:첫째|둘째|아이)\s*[(（]|"
    r"(?:첫째|둘째|아이)\s*[:：]\s*[가-힣]{2,4}(?:\b|\s)|"
    r"[가-힣]{2,4}(?:님|군|양)(?=\s|[,.!?]|$)",
    re.IGNORECASE,
)
Transport = Callable[[str, str, dict[str, Any] | None], dict[str, Any]]


class NotionBoardError(Exception):
    """The public board could not be used safely."""


@dataclass(frozen=True)
class BoardComment:
    id: str
    text: str = field(repr=False)
    author_id: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class BoardRow:
    key: str
    page_id: str
    menu: str
    status: str = "계획"
    owner: str = "미정"
    reactions: dict[str, str] = field(default_factory=dict)
    shopping: bool = False
    comments: tuple[BoardComment, ...] = ()
    minutes: int | None = None
    steps: str = ""
    recipe_link: str | None = None
    shopping_items: str | None = None
    menu_blocks: list[dict[str, Any]] | None = field(default=None, repr=False)

    @property
    def menu_needs_prefix(self) -> bool:
        return self.menu_blocks is not None and plain_text(
            self.menu_blocks
        ) != meal_title(self.key.rsplit(":", 1)[-1], self.menu)

    def corrected_menu_property(self) -> dict[str, Any]:
        """Replace the label while keeping the original menu's rich text."""
        meal = self.key.rsplit(":", 1)[-1]
        blocks = self.menu_blocks or []
        match = MEAL_PREFIX.match(plain_text(blocks))
        remaining_prefix = match.end() if match else 0
        corrected = rich_text(meal_title(meal, "") + (" " if self.menu else ""))
        for block in blocks:
            visible = plain_text([block])
            if remaining_prefix >= len(visible):
                remaining_prefix -= len(visible)
                continue
            kind = block.get("type", "text")
            value = block.get(kind, {})
            if remaining_prefix:
                if kind != "text":
                    return {"title": rich_text(meal_title(meal, self.menu))}
                value = {**value, "content": visible[remaining_prefix:]}
                remaining_prefix = 0
            corrected.append(
                {
                    "type": kind,
                    kind: value,
                    **(
                        {"annotations": block["annotations"]}
                        if "annotations" in block
                        else {}
                    ),
                }
            )
        return {"title": corrected}


@dataclass(frozen=True)
class PublishMeal:
    menu: str
    minutes: int | None
    steps: str
    status: str
    recipe_link: str | None
    shopping_items: str

    def optional_properties(self, columns: set[str]) -> dict[str, Any]:
        values = {
            "레시피": {"url": self.recipe_link},
            "살 재료": {"rich_text": rich_text(self.shopping_items)},
        }
        return {key: value for key, value in values.items() if key in columns}

    def properties(self, columns: set[str], *, meal: str) -> dict[str, Any]:
        return {
            "메뉴": {"title": rich_text(meal_title(meal, self.menu))},
            "조리 시간": {"number": self.minutes},
            "조리 순서": {"rich_text": rich_text(self.steps)},
            "상태": {"select": {"name": self.status}},
            **self.optional_properties(columns),
        }

    def matches_recipe(self, row: BoardRow) -> bool:
        return (row.menu, row.minutes, row.steps) == (
            self.menu,
            self.minutes,
            self.steps,
        )


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def notion_id(value: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise NotionBoardError(
            "노션 데이터 소스 또는 항목 ID를 확인해 주세요."
        ) from None


def rich_text(value: str) -> list[dict[str, Any]]:
    return [{"type": "text", "text": {"content": value}}] if value else []


def meal_title(meal: str, menu: str) -> str:
    label = f"[{MEAL_LABELS[meal]}]"
    return f"{label} {menu}" if menu else label


def plain_text(blocks: list[dict[str, Any]]) -> str:
    return "".join(
        block.get("plain_text", block.get("text", {}).get("content", ""))
        for block in blocks
    )


def property_value(properties: dict[str, Any], name: str, kind: str) -> Any:
    return properties[name][kind]


def select(properties: dict[str, Any], name: str) -> str | None:
    value = property_value(properties, name, "select")
    return value["name"] if value is not None else None


def read_row(page: dict[str, Any]) -> BoardRow | None:
    properties = page["properties"]
    chosen_date = property_value(properties, "날짜", "date")
    meal = MEAL_KEYS.get(select(properties, "끼니") or "")
    if chosen_date is None or meal is None:
        return None
    day = date.fromisoformat(chosen_date["start"].split("T", 1)[0])
    owner = select(properties, "담당") or "미정"
    status = select(properties, "상태") or "계획"
    reactions = {
        child: reaction
        for child in ("첫째", "둘째")
        if (reaction := select(properties, f"{child} 반응")) in REACTION_LABELS
    }
    minutes = property_value(properties, "조리 시간", "number")
    recipe = properties.get("레시피", {})
    shopping_items = properties.get("살 재료", {}).get("rich_text")
    menu_blocks = property_value(properties, "메뉴", "title")
    return BoardRow(
        key=f"{day}:{meal}",
        page_id=notion_id(page["id"]),
        menu=MEAL_PREFIX.sub("", plain_text(menu_blocks)),
        status=status if status in STATUS_LABELS else "계획",
        owner=owner if owner in OWNER_LABELS else "미정",
        reactions=reactions,
        shopping=property_value(properties, "장보기", "checkbox") is True,
        minutes=minutes if type(minutes) is int else None,
        steps=plain_text(property_value(properties, "조리 순서", "rich_text")),
        recipe_link=(recipe.get("url") or "") if "url" in recipe else None,
        shopping_items=plain_text(shopping_items)
        if isinstance(shopping_items, list)
        else None,
        menu_blocks=menu_blocks,
    )


class NotionBoard:
    def __init__(
        self,
        token: str,
        data_source_id: str,
        *,
        transport: Transport | None = None,
        private_terms: Iterable[str] = (),
    ):
        self.data_source_id = notion_id(data_source_id)
        self._token = token.strip()
        if not self._token and transport is None:
            raise NotionBoardError("노션 연결 설정을 확인해 주세요.")
        self._transport = transport or self._http_request
        self._private_terms = {
            key for term in private_terms if (key := normalized(term))
        }
        self._http_lock = Lock()
        self._publish_lock = Lock()
        self._next_call = 0.0

    def _http_request(
        self, method: str, path: str, body: dict[str, Any] | None
    ) -> dict[str, Any]:
        request = Request(
            f"{NOTION_API}{path}",
            data=None
            if body is None
            else json.dumps(body, ensure_ascii=False).encode(),
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "Notion-Version": NOTION_VERSION,
            },
            method=method,
        )
        with self._http_lock:
            sleep(max(0.0, self._next_call - monotonic()))
            self._next_call = monotonic() + REQUEST_INTERVAL
            with build_opener(NoRedirect()).open(request, timeout=10) as response:
                return json.load(response)

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        try:
            result = self._transport(method, path, body)
        except (OSError, ValueError):
            # HTTPError can contain a URL and upstream failures can contain request data.
            raise NotionBoardError("노션 보드 요청에 실패했어요.") from None
        if not isinstance(result, dict) or result.get("object") == "error":
            raise NotionBoardError("노션 보드 응답을 확인해 주세요.")
        return result

    def _pages(
        self, method: str, path: str, parameters: dict[str, Any]
    ) -> Iterator[dict[str, Any]]:
        cursor = None
        seen = set()
        while True:
            current = {**parameters, "page_size": 100}
            if cursor is not None:
                current["start_cursor"] = cursor
            response = (
                self._request("GET", f"{path}?{urlencode(current)}")
                if method == "GET"
                else self._request(method, path, current)
            )
            items = response.get("results")
            if not isinstance(items, list) or not all(
                isinstance(item, dict) for item in items
            ):
                raise NotionBoardError("노션 보드 목록을 확인해 주세요.")
            yield from items
            if not response.get("has_more"):
                return
            cursor = response.get("next_cursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise NotionBoardError("노션 보드 목록이 반복됐어요.")
            seen.add(cursor)

    def _rows(
        self, since: date | None = None, through: date | None = None
    ) -> Iterator[BoardRow]:
        parameters: dict[str, Any] = {}
        filters = [
            {"property": "날짜", "date": {comparison: bound.isoformat()}}
            for comparison, bound in (("on_or_after", since), ("on_or_before", through))
            if bound is not None
        ]
        if filters:
            parameters["filter"] = {"and": filters} if len(filters) > 1 else filters[0]
        try:
            for page in self._pages(
                "POST", f"/data_sources/{self.data_source_id}/query", parameters
            ):
                if not (page.get("archived") or page.get("in_trash")):
                    row = read_row(page)
                    if row is not None:
                        yield row
        except (KeyError, TypeError, AttributeError, ValueError):
            raise NotionBoardError("노션 보드의 칸과 값을 확인해 주세요.") from None

    def read_board(
        self, *, since: date | None = None, through: date | None = None
    ) -> list[BoardRow]:
        result = []
        try:
            for row in self._rows(since, through):
                comments = tuple(
                    BoardComment(
                        id=notion_id(comment["id"]),
                        text=plain_text(comment["rich_text"]),
                        author_id=comment.get("created_by", {}).get("id"),
                    )
                    for comment in self._pages(
                        "GET", "/comments", {"block_id": row.page_id}
                    )
                )
                result.append(replace(row, comments=comments))
        except (KeyError, TypeError, AttributeError, ValueError):
            raise NotionBoardError("노션 댓글 응답을 확인해 주세요.") from None
        return result

    def _publish_meal(self, meal: PlannedMeal, shopping_items: str = "") -> PublishMeal:
        proposal = meal.proposal
        eating_out = meal.skip_reason == "외식 일정"
        menu = MEAL_PREFIX.sub(
            "", meal.menu or ("외식" if eating_out else "이미 정한 끼니")
        )
        steps = list(proposal.steps) if proposal is not None else []
        if meal.backup:
            steps.append(f"늦잠 세트(2분) · {', '.join(meal.backup)}")
        values = [menu, *steps, shopping_items]
        if any(
            PRIVATE_REFERENCE.search(value)
            or any(term in normalized(value) for term in self._private_terms)
            or any(ord(char) < 32 for char in value)
            for value in values
        ):
            raise NotionBoardError(
                "공개 보드에 올릴 메뉴, 조리 순서와 재료를 확인해 주세요."
            )
        return PublishMeal(
            menu,
            proposal.minutes if proposal is not None else None,
            "\n".join(steps),
            "외식" if eating_out else "계획" if proposal is not None else "확정",
            recipe_url(menu) if meal.menu and menu else None,
            shopping_items,
        )

    def _optional_columns(self) -> set[str]:
        try:
            source = self._request("GET", f"/data_sources/{self.data_source_id}")
        except NotionBoardError:
            # The existing page fields can still be published without schema discovery.
            return set()
        properties = source.get("properties")
        if not isinstance(properties, dict):
            return set()
        return {
            name
            for name, kind in OPTIONAL_COLUMNS.items()
            if isinstance(properties.get(name), dict)
            and properties[name].get("type") == kind
        }

    def sync_plan(
        self,
        plan: WeeklyPlan,
        *,
        previous: WeeklyPlan | None = None,
        shopping: Mapping[str, str] | None = None,
        alternates: frozenset[str] = frozenset(),
    ) -> None:
        # Validate the whole batch before the first write. Fetch remote rows again on
        # every invocation so a successful create followed by a timeout is not repeated.
        shopping = shopping or {}
        meals = [
            (meal, self._publish_meal(meal, shopping.get(meal.key, "")))
            for meal in plan.meals
        ]
        with self._publish_lock:
            rows = list(self._rows(plan.start, plan.start + timedelta(days=6)))
            by_key = {row.key: row for row in rows}
            if len(by_key) != len(rows):
                raise NotionBoardError("노션 보드에 같은 날짜와 끼니가 두 줄 있어요.")
            columns = self._optional_columns()
            for meal, publish in meals:
                row = by_key.get(meal.key)
                if row is None:
                    self._create(meal, publish, columns)
                    continue
                properties = (
                    {"메뉴": row.corrected_menu_property()}
                    if row.menu_needs_prefix
                    else {}
                )
                baseline = previous.meal_for(meal.day, meal.meal) if previous else None
                if row.status != "외식" and publish.matches_recipe(row):
                    missing = set()
                    if row.recipe_link == "" and publish.recipe_link:
                        missing.add("레시피")
                    if (
                        meal.key in shopping
                        and row.shopping_items is not None
                        and row.shopping_items != publish.shopping_items
                        and not row.shopping
                    ):
                        missing.add("살 재료")
                    properties.update(publish.optional_properties(columns & missing))
                if (
                    baseline is not None
                    and baseline != meal
                    and row.status != "외식"
                    and (not row.shopping or meal.key in alternates)
                ):
                    before = self._publish_meal(baseline)
                    status_matches = row.status == before.status or (
                        row.status == "변경" and before.status == "계획"
                    )
                    if status_matches and before.matches_recipe(row):
                        updated = (
                            replace(publish, status="변경")
                            if publish.status == "계획"
                            else publish
                        )
                        if (
                            not updated.matches_recipe(row)
                            or updated.status != row.status
                        ):
                            properties.update(
                                updated.properties(columns, meal=meal.meal)
                            )
                            if row.shopping and meal.key in alternates:
                                properties["장보기"] = {"checkbox": False}
                if properties:
                    self._request(
                        "PATCH",
                        f"/pages/{row.page_id}",
                        {"properties": properties},
                    )

    def _create(
        self, meal: PlannedMeal, publish: PublishMeal, columns: set[str]
    ) -> None:
        properties = publish.properties(columns, meal=meal.meal)
        properties.update(
            {
                "날짜": {"date": {"start": meal.day.isoformat()}},
                "끼니": {"select": {"name": MEAL_LABELS[meal.meal]}},
                "담당": {"select": {"name": "미정"}},
                "첫째 반응": {"select": None},
                "둘째 반응": {"select": None},
                "장보기": {"checkbox": False},
            }
        )
        self._request(
            "POST",
            "/pages",
            {
                "parent": {
                    "type": "data_source_id",
                    "data_source_id": self.data_source_id,
                },
                "properties": properties,
            },
        )
