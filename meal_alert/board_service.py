"""Local snapshot and decision policy for the shared meal board."""

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from .board_shopping import shopping_name
from .domain import KST, MealEvent, Need, normalized
from .notion_board import BoardComment, BoardRow, NotionBoardError
from .state import Store
from .weekly_messages import shopping_by_meal, shopping_item_label
from .weekly_plan import PlannedMeal, WeeklyPlan

SCHEMA = """
CREATE TABLE IF NOT EXISTS board_health (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    last_poll TEXT,
    failed INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO board_health(id) VALUES (1);
CREATE TABLE IF NOT EXISTS board_snapshot (
    slot TEXT PRIMARY KEY,
    assigned INTEGER NOT NULL,
    away INTEGER NOT NULL,
    feedback TEXT NOT NULL,
    purchased TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS board_sync (
    start TEXT PRIMARY KEY,
    plan TEXT NOT NULL,
    shopping TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS board_seen_comments (
    fingerprint TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS board_notices (
    id INTEGER PRIMARY KEY,
    content TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending'
);
"""

POLL_INTERVAL = timedelta(minutes=5)
REACTIONS = {"잘 먹음", "조금 먹음", "안 먹음"}
ASSIGNMENT = re.compile(
    r"(?:내가|제가)\s*(?:할게(?:요)?|차릴게(?:요)?|준비할게(?:요)?)"
)
FEEDBACK = re.compile(
    r"(?P<child>첫째|둘째)(?:는|가|도)?\s*"
    r"(?P<reaction>잘\s*먹(?:었어(?:요)?|음)|조금\s*먹(?:었어(?:요)?|음)|안\s*먹(?:었어(?:요)?|음))"
)


class BoardClient(Protocol):
    def read_board(
        self, *, since: date | None = None, through: date | None = None
    ) -> list[BoardRow]: ...

    def sync_plan(
        self,
        plan: WeeklyPlan,
        *,
        previous: WeeklyPlan | None = None,
        shopping: Mapping[str, str] | None = None,
        alternates: frozenset[str] = frozenset(),
    ) -> None: ...


def canonical_author(value: str) -> str | None:
    try:
        return UUID(value).hex
    except ValueError:
        return None


def classify_comment(
    comment: BoardComment, members: frozenset[str]
) -> tuple[bool, dict[str, str]] | None:
    if not comment.author_id or canonical_author(comment.author_id) not in members:
        return None
    text = " ".join(comment.text.strip().rstrip(".!。！").split())
    if ASSIGNMENT.fullmatch(text):
        return True, {}
    if match := FEEDBACK.fullmatch(text):
        reaction = match["reaction"]
        state = (
            "잘 먹음"
            if reaction.startswith("잘")
            else "조금 먹음"
            if reaction.startswith("조금")
            else "안 먹음"
        )
        return False, {match["child"]: state}
    return None


class BoardService:
    def __init__(
        self, store: Store, client: BoardClient, members: Iterable[str] = ()
    ) -> None:
        self.store = store
        self.client = client
        self.members = frozenset(
            parsed for value in members if (parsed := canonical_author(value))
        )
        with store.transaction() as db:
            db.executescript(SCHEMA)

    def _claim_poll(self, now: datetime) -> bool:
        with self.store.transaction(write=True) as db:
            claimed = db.execute(
                """
                UPDATE board_health SET last_poll = ?
                WHERE id = 1 AND (last_poll IS NULL OR last_poll <= ?)
                """,
                (now.isoformat(), (now - POLL_INTERVAL).isoformat()),
            )
            return bool(claimed.rowcount)

    def _sync(self, today: date, rows: list[BoardRow]) -> None:
        with self.store.transaction() as db:
            drafts = db.execute(
                """
                SELECT DISTINCT d.start FROM weekly_drafts d
                JOIN weekly_meal_slots s ON s.draft_id = d.id
                WHERE d.status = 'approved' AND s.day >= ? ORDER BY d.start
                """,
                (today.isoformat(),),
            ).fetchall()
            all_meals = db.execute(
                "SELECT slot, meal, draft_id FROM weekly_meal_slots WHERE day >= ?",
                ((today - timedelta(days=6)).isoformat(),),
            ).fetchall()
            bindings = {
                row["start"]: (row["plan"], row["shopping"])
                for row in db.execute("SELECT start, plan, shopping FROM board_sync")
            }
            approved = {
                normalized(shopping_name(row["display_name"]))
                for row in db.execute("SELECT display_name FROM weekly_purchases")
            }
            draft_needs: dict[int, list[Need]] = {}
            alternate_drafts: set[int] = set()
            for row in db.execute(
                """
                SELECT DISTINCT d.id, d.needs, d.change_summary FROM weekly_drafts d
                JOIN weekly_meal_slots s ON s.draft_id = d.id
                WHERE s.day >= ? AND d.confirm_needs IS NOT NULL
                """,
                ((today - timedelta(days=6)).isoformat(),),
            ):
                if json.loads(row["change_summary"]).get("kind") == "meal_alternate":
                    alternate_drafts.add(row["id"])
                candidates = (
                    Need.model_validate(item) for item in json.loads(row["needs"])
                )
                draft_needs[row["id"]] = [
                    need
                    for need in candidates
                    if normalized(shopping_name(need.name)) not in approved
                ]
        active = {
            row["slot"]: PlannedMeal.model_validate_json(row["meal"])
            for row in all_meals
        }
        source_drafts = {row["slot"]: row["draft_id"] for row in all_meals}
        checked_slots = {row.key for row in rows if row.shopping}
        rows_by_key = {row.key: row for row in rows}
        for draft in drafts:
            start = date.fromisoformat(draft["start"])
            meals = [
                active[f"{start + timedelta(days=offset)}:{meal}"]
                for offset in range(7)
                for meal in ("breakfast", "dinner")
            ]
            plan = WeeklyPlan(start=start, meals=meals)
            old, last_shopping = bindings.get(draft["start"], (None, "{}"))
            plan_json = plan.model_dump_json()
            grouped: dict[str, list[Need]] = {}
            draft_ids = {source_drafts[meal.key] for meal in meals}
            for draft_id in draft_ids & draft_needs.keys():
                grouped.update(
                    (slot, items)
                    for slot, items in shopping_by_meal(
                        plan, draft_needs[draft_id]
                    ).items()
                    if source_drafts[slot] == draft_id
                )
            shopping_text = {
                meal.key: ", ".join(
                    shopping_item_label(item) for item in grouped.get(meal.key, ())
                )
                for meal in meals
                if source_drafts[meal.key] in draft_needs
            }
            previous = WeeklyPlan.model_validate_json(old) if old else None
            alternates = frozenset(
                meal.key
                for meal in meals
                if source_drafts[meal.key] in alternate_drafts
                and previous is not None
                and previous.meal_for(meal.day, meal.meal) != meal
            )
            old_shopping = json.loads(last_shopping)
            shopping = {
                meal.key: (
                    [item.name for item in grouped.get(meal.key, ())]
                    if meal.key in shopping_text
                    and (meal.key not in checked_slots or meal.key in alternates)
                    else old_shopping.get(meal.key, [])
                )
                for meal in meals
                if meal.proposal is not None
            }
            same_projection = old == plan_json and old_shopping == shopping
            needs_backfill = any(
                (row := rows_by_key.get(meal.key)) is not None
                and (
                    row.menu_needs_prefix
                    or (
                        row.menu == meal.menu
                        and row.status != "외식"
                        and (
                            row.recipe_link == ""
                            or (
                                row.shopping_items is not None
                                and not row.shopping
                                and meal.key in shopping_text
                                and row.shopping_items != shopping_text[meal.key]
                            )
                        )
                    )
                )
                for meal in meals
            )
            if same_projection and not needs_backfill:
                continue
            if alternates:
                self.client.sync_plan(
                    plan,
                    previous=previous,
                    shopping=shopping_text,
                    alternates=alternates,
                )
            else:
                self.client.sync_plan(plan, previous=previous, shopping=shopping_text)
            if same_projection:
                continue
            with self.store.transaction(write=True) as db:
                db.execute(
                    """
                    INSERT INTO board_sync VALUES (?, ?, ?)
                    ON CONFLICT(start) DO UPDATE SET plan = excluded.plan, shopping = excluded.shopping
                    """,
                    (draft["start"], plan_json, json.dumps(shopping)),
                )

    def poll(self, now: datetime) -> None:
        local = now.astimezone(KST)
        if not self._claim_poll(local):
            return
        try:
            today = local.date()
            rows = self.client.read_board(
                since=today - timedelta(days=28), through=today + timedelta(days=13)
            )
            if len({row.key for row in rows}) != len(rows):
                raise NotionBoardError("노션 보드에서 같은 끼니가 겹쳐요.")
            self._store_snapshot(rows)
            self._sync(today, rows)
        except NotionBoardError:
            with self.store.transaction(write=True) as db:
                changed = db.execute(
                    "UPDATE board_health SET failed = 1 WHERE id = 1 AND failed = 0"
                )
                if changed.rowcount:
                    db.execute(
                        "INSERT INTO board_notices(content) VALUES (?)",
                        (
                            "노션 보드를 갱신하지 못했어요. 마지막으로 읽은 값으로 판단할게요.",
                        ),
                    )
                    self.store._log(db, "board", "board_unavailable", {})
            return
        with self.store.transaction(write=True) as db:
            db.execute("UPDATE board_health SET failed = 0 WHERE id = 1")

    def _store_snapshot(self, rows: list[BoardRow]) -> None:
        with self.store.transaction(write=True) as db:
            bindings: dict[str, tuple[PlannedMeal, list[str]]] = {}
            for saved in db.execute(
                "SELECT plan, shopping FROM board_sync ORDER BY start"
            ):
                plan = WeeklyPlan.model_validate_json(saved["plan"])
                shopping = json.loads(saved["shopping"])
                for meal in plan.meals:
                    bindings[meal.key] = meal, shopping.get(meal.key, [])
            db.execute("DELETE FROM board_snapshot")
            for row in rows:
                assigned = row.owner in ("배우자", "H" + "J")
                reactions: dict[str, str] = {}
                for comment in row.comments:
                    if parsed := classify_comment(comment, self.members):
                        assigned |= parsed[0]
                        reactions.update(parsed[1])
                    else:
                        self._ask_once(db, row.key, comment.id)
                reactions.update(
                    (child, reaction)
                    for child, reaction in row.reactions.items()
                    if child in ("첫째", "둘째") and reaction in REACTIONS
                )
                feedback: list[str] = []
                purchased: list[str] = []
                if binding := bindings.get(row.key):
                    meal, candidates = binding
                    if meal.menu and normalized(meal.menu) == normalized(row.menu):
                        feedback = [
                            f"{meal.menu} · {child} {reaction}"
                            for child, reaction in sorted(reactions.items())
                        ]
                        if row.shopping:
                            purchased = sorted(set(candidates))
                db.execute(
                    "INSERT INTO board_snapshot VALUES (?, ?, ?, ?, ?)",
                    (
                        row.key,
                        assigned,
                        row.status == "외식",
                        json.dumps(feedback),
                        json.dumps(purchased),
                    ),
                )
            self.store._log(
                db,
                "board",
                "tool_called",
                {"tool": "read_board", "result": {"row_count": len(rows)}},
            )

    def _ask_once(self, db: Any, slot: str, comment_id: str) -> None:
        finger = hashlib.sha256(comment_id.encode()).hexdigest()
        if not db.execute(
            "INSERT OR IGNORE INTO board_seen_comments VALUES (?)", (finger,)
        ).rowcount:
            return
        day, _, meal = slot.partition(":")
        if meal not in ("breakfast", "dinner"):
            return
        label = "아침" if meal == "breakfast" else "저녁"
        notice = (
            f"노션 {day} {label} 댓글의 뜻을 확인해 주세요. "
            "담당이나 아이 반응을 뜻하면 보드에서 해당 칸을 골라 주세요."
        )
        db.execute(
            "INSERT INTO board_notices(content) VALUES (?)",
            (notice,),
        )
        self.store._log(db, slot, "board_comment_clarification", {})

    def hold_reason(self, event: MealEvent) -> str | None:
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT assigned, away FROM board_snapshot WHERE slot = ?", (event.key,)
            ).fetchone()
        if row is None:
            return None
        if row["away"]:
            return "노션 보드에 외식으로 표시된 끼니예요."
        if row["assigned"]:
            return "노션 보드에서 담당이 정해졌어요."
        return None

    def assignment(self, event: MealEvent) -> str:
        matches = [
            row
            for row in self.client.read_board(
                since=event.meal_date, through=event.meal_date
            )
            if row.key == event.key
        ]
        if len(matches) != 1:
            raise NotionBoardError("끼니 담당을 확정할 수 없어요.")
        row = matches[0]
        if row.status == "외식":
            return "away"
        if row.owner == "H" + "J":
            return "owner"
        if row.owner == "배우자":
            return "spouse"
        if any(
            parsed[0]
            for comment in row.comments
            if (parsed := classify_comment(comment, self.members))
        ):
            return "unknown"
        return "unassigned"

    def feedback(self, start: date) -> list[str]:
        with self.store.transaction() as db:
            rows = db.execute(
                "SELECT feedback FROM board_snapshot WHERE slot >= ? AND slot < ? ORDER BY slot",
                ((start - timedelta(days=28)).isoformat(), start.isoformat()),
            ).fetchall()
        return list(dict.fromkeys(text for row in rows for text in json.loads(row[0])))

    def inventory(self, day: date) -> list[str]:
        with self.store.transaction() as db:
            rows = db.execute(
                "SELECT purchased FROM board_snapshot WHERE slot >= ? ORDER BY slot",
                (day.isoformat(),),
            ).fetchall()
        return list(dict.fromkeys(item for row in rows for item in json.loads(row[0])))

    def take_notice(self) -> tuple[int, str] | None:
        with self.store.transaction(write=True) as db:
            row = db.execute(
                """
                UPDATE board_notices SET state = 'sending'
                WHERE id = (SELECT id FROM board_notices WHERE state = 'pending' ORDER BY id LIMIT 1)
                RETURNING id, content
                """
            ).fetchone()
        return (row["id"], row["content"]) if row is not None else None

    def finish_notice(self, notice_id: int, success: bool) -> None:
        with self.store.transaction(write=True) as db:
            db.execute(
                "UPDATE board_notices SET state = ? WHERE id = ? AND state = 'sending'",
                ("sent" if success else "failed", notice_id),
            )
