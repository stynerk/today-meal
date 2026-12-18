"""SQLite persistence for weekly drafts, approvals, and question delivery."""

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from .board_shopping import board_needs, shopping_name
from .domain import KST, MealEvent, MealProposal, Need, normalized
from .state import Store
from .weekly_approval import CardKind, WeeklyKind, WeeklyTarget
from .weekly_changes import shopping_changes
from .weekly_messages import (
    date_heading,
    format_week_plan,
    format_week_shopping,
    shopping_item_label,
)
from .weekly_plan import PlannedMeal, WeeklyPlan, weekly_needs

if TYPE_CHECKING:
    from .kakao_notices import KakaoNotices

SCHEMA = """
CREATE TABLE IF NOT EXISTS weekly_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL
);
INSERT OR IGNORE INTO weekly_meta VALUES (1, 0);

CREATE TABLE IF NOT EXISTS weekly_drafts (
    id INTEGER PRIMARY KEY,
    start TEXT NOT NULL,
    plan TEXT NOT NULL,
    needs TEXT NOT NULL,
    confirm_needs TEXT,
    base_revision INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    shopping TEXT NOT NULL DEFAULT 'pending',
    source_message INTEGER UNIQUE,
    added_inventory TEXT NOT NULL DEFAULT '[]',
    change_summary TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS weekly_meal_slots (
    slot TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    draft_id INTEGER NOT NULL REFERENCES weekly_drafts(id),
    meal TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS weekly_inventory (
    item TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    available_from TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS weekly_purchases (
    item TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    needed_on TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS weekly_questions (
    start TEXT PRIMARY KEY,
    due_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'waiting',
    fixed TEXT NOT NULL DEFAULT '{}',
    excluded TEXT NOT NULL DEFAULT '{}',
    lease_until TEXT
);

CREATE TABLE IF NOT EXISTS weekly_notices (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    content TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending'
);

CREATE TABLE IF NOT EXISTS weekly_notice_messages (
    message_id INTEGER PRIMARY KEY,
    draft_id INTEGER NOT NULL,
    kind TEXT NOT NULL
);
"""


class WeeklyStateChanged(ValueError):
    """The approved plan changed before this draft could be saved."""


@dataclass(frozen=True)
class PlanningContext:
    revision: int
    existing: list[PlannedMeal]
    approved: list[str]
    deferred: list[str]


@dataclass(frozen=True)
class WeeklyQuestion:
    start: date
    fixed: dict[str, str]
    excluded: dict[str, str]
    lease_until: str


def _decode_needs(value: str | None) -> list[Need]:
    return [Need.model_validate(item) for item in json.loads(value or "[]")]


def _encode_needs(needs: Sequence[Need]) -> str:
    return json.dumps(
        [need.model_dump(mode="json") for need in needs], ensure_ascii=False
    )


def format_plan(
    draft_id: int,
    plan: WeeklyPlan,
    needs: list[Need],
    confirm_needs: Sequence[Need] = (),
) -> str:
    return (
        f"{format_week_plan(draft_id, plan)}\n\n{format_week_shopping(plan, needs, confirm_needs)}\n\n"
        f"식단을 쓰려면 `주간 계획 승인 {draft_id}`을 보내 주세요. 바꿀 끼니는 글로 알려 주세요."
    )


def shopping_notice(
    draft_id: int,
    plan: WeeklyPlan,
    needs: list[Need],
    shopping_state: str,
    confirm_needs: Sequence[Need] = (),
) -> str:
    content = format_week_shopping(plan, needs, confirm_needs)
    if needs and shopping_state == "pending":
        content += f"\n\n담으려면 `주간 장보기 승인 {draft_id}`을 보내 주세요."
    elif needs and shopping_state == "approved":
        content += "\n\n이미 승인한 장보기 목록이에요."
    return content


def format_change(trace: dict[str, Any]) -> str:
    summary = [
        trace["reason"],
        "바뀐 끼니 · "
        + ", ".join(
            key.replace(":breakfast", " 아침").replace(":dinner", " 저녁")
            for key in trace["changed_meals"]
        ),
    ]
    if trace.get("silence_reason"):
        summary.append(f"알림을 쉬는 이유 · {trace['silence_reason']}")
    for item in trace["shopping_dates"]:
        before, after = item["before"] or "없음", item["after"] or "없음"
        summary.append(f"장보기 날짜 · {item['item']} {before} → {after}")
    if trace.get("defer_reason"):
        summary.append(trace["defer_reason"])
    return "\n".join(summary)


class WeeklyStore:
    def __init__(self, store: Store):
        self.store = store
        with store.transaction() as db:
            db.executescript(SCHEMA)
        with store.transaction(write=True) as db:
            if not any(
                column["name"] == "confirm_needs"
                for column in db.execute("PRAGMA table_info(weekly_drafts)")
            ):
                db.execute("ALTER TABLE weekly_drafts ADD COLUMN confirm_needs TEXT")

    @staticmethod
    def _revision(db: Any) -> int:
        return db.execute("SELECT revision FROM weekly_meta WHERE id = 1").fetchone()[0]

    @staticmethod
    def _outbox(db: Any, name: str, content: str) -> bool:
        row = db.execute(
            "INSERT OR IGNORE INTO weekly_notices(name, content) VALUES (?, ?)",
            (name, content),
        )
        return bool(row.rowcount)

    @staticmethod
    def _approved_inventory(db: Any, day: date) -> list[str]:
        stocked = {
            row["item"]: (row["name"], row["available_from"])
            for row in db.execute(
                "SELECT item, name, available_from FROM weekly_inventory WHERE available_from <= ?",
                (day.isoformat(),),
            )
        }
        if not stocked:
            return []
        since = min(row[1] for row in stocked.values())
        for row in db.execute(
            "SELECT day, meal FROM weekly_meal_slots WHERE day >= ? AND day < ?",
            (since, day.isoformat()),
        ):
            meal = PlannedMeal.model_validate_json(row["meal"])
            if meal.proposal is None:
                continue
            for ingredient in meal.proposal.ingredients:
                key = normalized(ingredient)
                if key in stocked and row["day"] >= stocked[key][1]:
                    stocked.pop(key)
        return [value[0] for _, value in sorted(stocked.items())]

    def context(self, start: date) -> PlanningContext:
        with self.store.transaction() as db:
            db.execute("BEGIN")
            revision = self._revision(db)
            existing = [
                PlannedMeal.model_validate_json(row["meal"])
                for row in db.execute(
                    "SELECT meal FROM weekly_meal_slots WHERE day BETWEEN ? AND ? ORDER BY slot",
                    (start.isoformat(), (start + timedelta(days=6)).isoformat()),
                )
            ]
            approved = self._approved_inventory(db, start)
            deferred: dict[str, str] = {}
            row = db.execute(
                """
                SELECT details FROM trace
                WHERE action = 'weekly_change_approved' AND event_key < ?
                ORDER BY id DESC LIMIT 1
                """,
                (f"{start}:week",),
            ).fetchone()
            if row:
                for item in json.loads(row["details"]).get("deferred_ingredients", []):
                    if isinstance(item, str):
                        deferred[normalized(item)] = item
        return PlanningContext(revision, existing, approved, list(deferred.values()))

    def approved_inventory(self, day: date) -> list[str]:
        with self.store.transaction() as db:
            db.execute("BEGIN")
            return self._approved_inventory(db, day)

    def meal_for(self, day: date, meal: str) -> PlannedMeal | None:
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT meal FROM weekly_meal_slots WHERE slot = ?", (f"{day}:{meal}",)
            ).fetchone()
        return PlannedMeal.model_validate_json(row["meal"]) if row else None

    @staticmethod
    def _active_plan(db: sqlite3.Connection, slot: str) -> WeeklyPlan | None:
        row = db.execute(
            """
            SELECT d.start FROM weekly_drafts d JOIN weekly_meal_slots s ON s.draft_id = d.id
            WHERE s.slot = ? AND d.status = 'approved'
            """,
            (slot,),
        ).fetchone()
        if row is None:
            return None
        start = date.fromisoformat(row["start"])
        return WeeklyPlan(
            start=start,
            meals=[
                PlannedMeal.model_validate_json(item["meal"])
                for item in db.execute(
                    """
                    SELECT meal FROM weekly_meal_slots
                    WHERE day BETWEEN ? AND ? ORDER BY slot
                    """,
                    (start.isoformat(), (start + timedelta(days=6)).isoformat()),
                )
            ],
        )

    def alternate_context(self, event: MealEvent) -> tuple[int, WeeklyPlan] | None:
        with self.store.transaction() as db:
            db.execute("BEGIN")
            revision = self._revision(db)
            plan = self._active_plan(db, event.key)
        return (revision, plan) if plan is not None else None

    def approve_alternate(
        self,
        db: sqlite3.Connection,
        payload: dict[str, Any],
        *,
        board_inventory: Sequence[str] = (),
    ) -> bool:
        revision = payload["weekly_alternate"]["revision"]
        if revision != self._revision(db):
            return False
        event = MealEvent.model_validate(payload["event"])
        current = self._active_plan(db, event.key)
        if current is None:
            return False
        target = current.meal_for(event.meal_date, event.meal)
        if target is None or target.proposal is None:
            return False
        proposal = MealProposal.model_validate(
            {
                name: payload[name]
                for name in MealProposal.model_fields
                if name in payload
            }
        )
        if normalized(proposal.menu) in {
            normalized(meal.menu) for meal in current.meals if meal.menu
        }:
            return False
        replacement = PlannedMeal(
            day=target.day, meal=target.meal, proposal=proposal, backup=target.backup
        )
        updated = WeeklyPlan(
            start=current.start,
            meals=[
                replacement if meal.key == event.key else meal for meal in current.meals
            ],
        )
        missing = {normalized(shopping_name(name)) for name in payload["missing"]}
        uncertain = {normalized(shopping_name(name)) for name in payload["uncertain"]}
        needs = {}
        confirmations = {}
        for ingredient in proposal.ingredients:
            name = shopping_name(ingredient)
            key = normalized(name)
            if key in missing or key in uncertain:
                (needs if key in missing else confirmations).setdefault(
                    key,
                    Need(
                        name=name,
                        needed_on=event.meal_date,
                        quantity=replacement.ingredient_quantity(ingredient),
                    ),
                )
        before = board_needs(current, [])
        after = board_needs(updated, [])
        affected = {
            normalized(shopping_name(name))
            for name in (*target.proposal.ingredients, *proposal.ingredients)
        }
        dates = [
            change
            for change in shopping_changes(before, after)
            if normalized(change["item"]) in affected
        ]
        db.executemany(
            """
            UPDATE weekly_purchases SET needed_on = ?
            WHERE item = ? AND needed_on = ?
            """,
            [
                (change["after"], normalized(change["item"]), change["before"])
                for change in dates
                if change["before"] and change["after"]
            ],
        )
        retained = {normalized(need.name) for need in after}
        db.executemany(
            "INSERT OR IGNORE INTO weekly_inventory(item, name, available_from) VALUES (?, ?, ?)",
            [
                (
                    normalized(shopping_name(name)),
                    shopping_name(name),
                    event.meal_date.isoformat(),
                )
                for name in board_inventory
            ],
        )
        stocked = {
            row["item"] for row in db.execute("SELECT item FROM weekly_inventory")
        }
        deferred = [
            name
            for name in target.proposal.ingredients
            if normalized(shopping_name(name)) in stocked - retained
        ]
        summary = {
            "kind": "meal_alternate",
            "reason": proposal.reason,
            "changed_meals": [event.key],
            "shopping_dates": dates,
            "deferred_ingredients": deferred,
        }
        draft_id = db.execute(
            """
            INSERT INTO weekly_drafts(start, plan, needs, confirm_needs, base_revision, status, change_summary)
            VALUES (?, ?, ?, ?, ?, 'approved', ?) RETURNING id
            """,
            (
                current.start.isoformat(),
                updated.model_dump_json(),
                _encode_needs(list(needs.values())),
                _encode_needs(list(confirmations.values())),
                revision,
                json.dumps(summary, ensure_ascii=False),
            ),
        ).fetchone()["id"]
        db.execute(
            "UPDATE weekly_meal_slots SET draft_id = ?, meal = ? WHERE slot = ?",
            (draft_id, replacement.model_dump_json(), event.key),
        )
        self._refresh_prior_shopping(db, current.start, event.key, affected)
        db.execute("UPDATE weekly_meta SET revision = revision + 1 WHERE id = 1")
        if needs or confirmations:
            label = "아침" if replacement.meal == "breakfast" else "저녁"
            notice = [f"**{date_heading(event.meal_date)} [{label}] 장보기 변경**"]
            if needs:
                notice.append(
                    "살 재료 · " + ", ".join(map(shopping_item_label, needs.values()))
                )
                notice.append(f"담으려면 `주간 장보기 승인 {draft_id}`을 보내 주세요.")
            if confirmations:
                notice.append(
                    "집에 있나요? · "
                    + ", ".join(need.name for need in confirmations.values())
                )
            self._outbox(db, f"shopping:{draft_id}", "\n".join(notice))
        self.store._log(db, f"{current.start}:week", "weekly_change_approved", summary)
        return True

    def _refresh_prior_shopping(
        self, db: sqlite3.Connection, start: date, slot: str, affected: set[str]
    ) -> None:
        # Earlier cards still own the pending purchases of their unchanged slots.
        rows = db.execute(
            """
            SELECT s.draft_id, s.meal, d.needs, d.confirm_needs
            FROM weekly_meal_slots s JOIN weekly_drafts d ON s.draft_id = d.id
            WHERE d.start = ? AND d.shopping = 'pending' AND s.slot != ?
            ORDER BY s.slot
            """,
            (start.isoformat(), slot),
        ).fetchall()
        sources: dict[int, list[sqlite3.Row]] = {}
        for row in rows:
            sources.setdefault(row["draft_id"], []).append(row)
        for draft_id, slots in sources.items():
            meals = (PlannedMeal.model_validate_json(row["meal"]) for row in slots)
            earliest: dict[str, date] = {}
            for meal in meals:
                ingredients = meal.proposal.ingredients if meal.proposal else []
                for name in (*ingredients, *meal.backup):
                    earliest.setdefault(normalized(shopping_name(name)), meal.day)

            def adjust(needs: list[Need], days: dict[str, date]) -> list[Need]:
                result = []
                for need in needs:
                    key = normalized(shopping_name(need.name))
                    if key not in affected:
                        result.append(need)
                    elif key in days:
                        result.append(need.model_copy(update={"needed_on": days[key]}))
                return result

            row = slots[0]
            needs = _decode_needs(row["needs"])
            checks = _decode_needs(row["confirm_needs"])
            after_needs, after_checks = (
                adjust(needs, earliest),
                adjust(checks, earliest),
            )
            if (needs, checks) != (after_needs, after_checks):
                db.execute(
                    "UPDATE weekly_drafts SET needs = ?, confirm_needs = ? WHERE id = ?",
                    (_encode_needs(after_needs), _encode_needs(after_checks), draft_id),
                )

    def plan_for(self, day: date) -> WeeklyPlan | None:
        with self.store.transaction() as db:
            db.execute("BEGIN")
            row = db.execute(
                """
                SELECT d.plan FROM weekly_drafts d JOIN weekly_meal_slots s ON s.draft_id = d.id
                WHERE s.day = ? ORDER BY d.id DESC LIMIT 1
                """,
                (day.isoformat(),),
            ).fetchone()
            if row is None:
                return None
            plan = WeeklyPlan.model_validate_json(row["plan"])
            active = {
                row["slot"]: PlannedMeal.model_validate_json(row["meal"])
                for row in db.execute(
                    "SELECT slot, meal FROM weekly_meal_slots WHERE day BETWEEN ? AND ?",
                    (
                        plan.start.isoformat(),
                        (plan.start + timedelta(days=6)).isoformat(),
                    ),
                )
            }
        return WeeklyPlan(
            start=plan.start, meals=[active[item.key] for item in plan.meals]
        )

    def pending(self, start: date) -> tuple[int, WeeklyPlan] | None:
        with self.store.transaction() as db:
            row = db.execute(
                """
                SELECT id, plan FROM weekly_drafts WHERE start = ? AND status = 'draft'
                AND base_revision = (SELECT revision FROM weekly_meta WHERE id = 1)
                ORDER BY id DESC LIMIT 1
                """,
                (start.isoformat(),),
            ).fetchone()
        if row:
            return row["id"], WeeklyPlan.model_validate_json(row["plan"])
        return None

    def pending_for(self, day: date) -> tuple[int, WeeklyPlan, list[str]] | None:
        with self.store.transaction() as db:
            row = db.execute(
                """
                SELECT id, plan, added_inventory FROM weekly_drafts
                WHERE status = 'draft' AND start BETWEEN ? AND ?
                AND base_revision = (SELECT revision FROM weekly_meta WHERE id = 1)
                ORDER BY id DESC LIMIT 1
                """,
                ((day - timedelta(days=6)).isoformat(), day.isoformat()),
            ).fetchone()
        if row:
            return (
                row["id"],
                WeeklyPlan.model_validate_json(row["plan"]),
                json.loads(row["added_inventory"]),
            )
        return None

    def format_draft(self, draft_id: int) -> str:
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT plan, needs, confirm_needs FROM weekly_drafts WHERE id = ?",
                (draft_id,),
            ).fetchone()
        if row is None:
            raise LookupError("주간 식단 초안을 찾지 못했어요.")
        plan = WeeklyPlan.model_validate_json(row["plan"])
        return format_plan(
            draft_id,
            plan,
            _decode_needs(row["needs"]),
            _decode_needs(row["confirm_needs"]),
        )

    def queue_format_resend(
        self, day: date, draft_id: int | None = None
    ) -> tuple[int, bool] | None:
        with self.store.transaction(write=True) as db:
            row = db.execute(
                """
                SELECT id, status, plan, needs, confirm_needs, shopping FROM weekly_drafts d
                WHERE (? IS NULL OR d.id = ?)
                  AND (
                    (d.status = 'draft' AND d.base_revision = (SELECT revision FROM weekly_meta WHERE id = 1)
                        AND (d.start BETWEEN ? AND ? OR ? IS NOT NULL))
                    OR (d.status = 'approved' AND EXISTS (
                        SELECT 1 FROM weekly_meal_slots s WHERE s.draft_id = d.id AND s.day = ?
                    ))
                  )
                ORDER BY d.id DESC LIMIT 1
                """,
                (
                    draft_id,
                    draft_id,
                    (day - timedelta(days=6)).isoformat(),
                    day.isoformat(),
                    draft_id,
                    day.isoformat(),
                ),
            ).fetchone()
            if row is None:
                return None
            selected = row["id"]
            plan = WeeklyPlan.model_validate_json(row["plan"])
            needs = _decode_needs(row["needs"])
            confirm_needs = _decode_needs(row["confirm_needs"])
            if row["status"] == "approved":
                # An overlapping approved plan can have replaced part of this original week.
                active = {
                    slot["slot"]: PlannedMeal.model_validate_json(slot["meal"])
                    for slot in db.execute(
                        "SELECT slot, meal FROM weekly_meal_slots WHERE day BETWEEN ? AND ?",
                        (
                            plan.start.isoformat(),
                            (plan.start + timedelta(days=6)).isoformat(),
                        ),
                    )
                }
                plan = WeeklyPlan(
                    start=plan.start, meals=[active[item.key] for item in plan.meals]
                )
                content = f"{format_week_plan(selected, plan, approved=True)}\n\n{shopping_notice(selected, plan, needs, row['shopping'], confirm_needs)}"
            else:
                content = format_plan(selected, plan, needs, confirm_needs)
            inserted = self._outbox(db, f"format-resend-buttons:{selected}", content)
            if inserted:
                db.execute(
                    "UPDATE weekly_notices SET state = 'failed' WHERE state = 'pending' AND name IN (?, ?, ?)",
                    (
                        f"draft:{selected}",
                        f"shopping:{selected}",
                        f"format-resend:{selected}",
                    ),
                )
                self.store._log(
                    db,
                    f"{plan.start}:week",
                    "weekly_format_resend_queued",
                    {"draft_id": selected, "plan_state": row["status"]},
                )
            return selected, inserted

    def save_draft(
        self,
        plan: WeeklyPlan,
        needs: list[Need],
        expected_revision: int,
        *,
        expected_pending: int | None = None,
        source_message: int | None = None,
        trace: dict[str, Any] | None = None,
        added_inventory: list[str] | None = None,
        confirm_needs: Sequence[Need] = (),
        preview: Sequence[str] = (),
    ) -> int:
        serialized = plan.model_dump_json()
        purchases = _encode_needs(needs)
        confirmations = _encode_needs(confirm_needs)
        with self.store.transaction(write=True) as db:
            if expected_revision != self._revision(db):
                raise WeeklyStateChanged(
                    "승인된 계획이 달라졌어요. 초안을 다시 준비해 주세요."
                )
            if source_message is not None:
                earlier = db.execute(
                    "SELECT id FROM weekly_drafts WHERE source_message = ?",
                    (source_message,),
                ).fetchone()
                if earlier is not None:
                    return earlier["id"]
            earlier = db.execute(
                """
                SELECT id FROM weekly_drafts WHERE start = ? AND plan = ? AND needs = ? AND confirm_needs = ?
                AND status = 'draft' AND base_revision = ?
                """,
                (
                    plan.start.isoformat(),
                    serialized,
                    purchases,
                    confirmations,
                    expected_revision,
                ),
            ).fetchone()
            if earlier is not None:
                return earlier["id"]
            pending = db.execute(
                """
                SELECT id FROM weekly_drafts WHERE start = ? AND status = 'draft'
                AND base_revision = ? ORDER BY id DESC LIMIT 1
                """,
                (plan.start.isoformat(), expected_revision),
            ).fetchone()
            if (pending["id"] if pending is not None else None) != expected_pending:
                raise WeeklyStateChanged("주간 초안이 달라졌어요. 다시 확인해 주세요.")
            db.execute(
                """
                UPDATE weekly_notices SET state = 'failed' WHERE state = 'pending'
                AND name IN (SELECT 'draft:' || id FROM weekly_drafts WHERE start = ? AND status = 'draft')
                """,
                (plan.start.isoformat(),),
            )
            db.execute(
                "UPDATE weekly_drafts SET status = 'superseded' WHERE start = ? AND status = 'draft'",
                (plan.start.isoformat(),),
            )
            row = db.execute(
                """
                INSERT INTO weekly_drafts(
                    start, plan, needs, confirm_needs, base_revision, source_message, added_inventory, change_summary
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id
                """,
                (
                    plan.start.isoformat(),
                    serialized,
                    purchases,
                    confirmations,
                    expected_revision,
                    source_message,
                    json.dumps(added_inventory or [], ensure_ascii=False),
                    json.dumps(trace or {}, ensure_ascii=False),
                ),
            ).fetchone()
            draft_id = row["id"]
            content = format_plan(draft_id, plan, needs, confirm_needs)
            if preview:
                content = "\n".join(preview) + "\n\n" + content
            elif trace:
                content = f"{format_change(trace)}\n\n{content}"
            self._outbox(db, f"draft:{draft_id}", content)
            self.store._log(
                db,
                f"{plan.start}:week",
                "weekly_change_prepared" if trace else "weekly_draft_prepared",
                trace
                or {"start": plan.start.isoformat(), "meal_count": len(plan.meals)},
            )
            return draft_id

    @staticmethod
    def _stock(db: Any, names: list[str], stocked_from: str) -> None:
        db.executemany(
            """
            INSERT INTO weekly_inventory(item, name, available_from) VALUES (?, ?, ?)
            ON CONFLICT(item) DO UPDATE SET name = excluded.name, available_from = excluded.available_from
            """,
            [(normalized(name), name, stocked_from) for name in names],
        )

    @staticmethod
    def _eligible(db: sqlite3.Connection, row: sqlite3.Row, kind: CardKind) -> bool:
        if kind == "plan":
            return row["status"] == "draft" and row[
                "base_revision"
            ] == WeeklyStore._revision(db)
        if (
            row["status"] != "approved"
            or row["shopping"] != "pending"
            or not _decode_needs(row["needs"])
        ):
            return False
        newer = db.execute(
            """
            SELECT 1 FROM weekly_drafts
            WHERE start = ? AND status = 'draft' AND base_revision = ?
                AND json_extract(change_summary, '$.source_shopping_draft') = ?
            """,
            (row["start"], WeeklyStore._revision(db), row["id"]),
        ).fetchone()
        if newer is not None:
            return False
        count = db.execute(
            "SELECT count(*) FROM weekly_meal_slots WHERE draft_id = ?", (row["id"],)
        ).fetchone()[0]
        if json.loads(row["change_summary"]).get("kind") == "meal_alternate":
            return count == 1
        if count in (0, 14):
            return count == 14
        conflicts = db.execute(
            """
            SELECT 1 FROM weekly_meal_slots s
            JOIN weekly_drafts d ON d.id = s.draft_id
            WHERE s.day BETWEEN ? AND ? AND s.draft_id != ?
            AND (d.start != ? OR COALESCE(json_extract(d.change_summary, '$.kind'), '') != 'meal_alternate')
            LIMIT 1
            """,
            (
                row["start"],
                (date.fromisoformat(row["start"]) + timedelta(days=6)).isoformat(),
                row["id"],
                row["start"],
            ),
        ).fetchone()
        return conflicts is None

    def approval_candidates(self, kind: WeeklyKind, today: date) -> list[int]:
        with self.store.transaction() as db:
            rows = db.execute(
                """
                SELECT * FROM weekly_drafts WHERE start >= ? AND status IN ('draft','approved')
                ORDER BY id DESC
                """,
                ((today - timedelta(days=6)).isoformat(),),
            )
            return [
                row["id"]
                for row in rows
                if (kind != "shopping" and self._eligible(db, row, "plan"))
                or (kind != "plan" and self._eligible(db, row, "shopping"))
            ]

    @staticmethod
    def _expired(row: sqlite3.Row, today: date) -> bool:
        return date.fromisoformat(row["start"]) + timedelta(days=6) < today

    def plan_edit_source(
        self, draft_id: int, today: date
    ) -> tuple[int, WeeklyPlan, list[str]] | None:
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT * FROM weekly_drafts WHERE id = ?", (draft_id,)
            ).fetchone()
            if (
                row is None
                or self._expired(row, today)
                or not self._eligible(db, row, "plan")
            ):
                return None
            return (
                self._revision(db),
                WeeklyPlan.model_validate_json(row["plan"]),
                json.loads(row["added_inventory"]),
            )

    def shopping_edit_source(
        self, draft_id: int, today: date
    ) -> tuple[int, WeeklyPlan, list[Need], list[Need]] | None:
        with self.store.transaction() as db:
            db.execute("BEGIN")
            row = db.execute(
                "SELECT * FROM weekly_drafts WHERE id = ?", (draft_id,)
            ).fetchone()
            if (
                row is None
                or self._expired(row, today)
                or not self._eligible(db, row, "shopping")
            ):
                return None
            active = db.execute(
                "SELECT slot FROM weekly_meal_slots WHERE draft_id = ? LIMIT 1",
                (draft_id,),
            ).fetchone()
            if (
                active is None
                or (plan := self._active_plan(db, active["slot"])) is None
            ):
                return None
            return (
                self._revision(db),
                plan,
                _decode_needs(row["needs"]),
                _decode_needs(row["confirm_needs"]),
            )

    def target_available(self, target: WeeklyTarget, today: date | None = None) -> bool:
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT * FROM weekly_drafts WHERE id = ?", (target.draft_id,)
            ).fetchone()
            return (
                row is not None
                and (today is None or not self._expired(row, today))
                and self._eligible(db, row, target.kind)
            )

    def approval_problem(
        self, draft_id: int, kind: WeeklyKind, today: date | None = None
    ) -> str:
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT * FROM weekly_drafts WHERE id = ?", (draft_id,)
            ).fetchone()
            if row is None:
                return f"{draft_id}번 초안을 찾지 못했어요."
            if today is not None and self._expired(row, today):
                return "이미 끝난 주간 계획이에요. 현재 주간 계획을 확인해 주세요."
            if row["status"] == "superseded" or (
                row["status"] == "draft" and row["base_revision"] != self._revision(db)
            ):
                return (
                    "초안을 만든 뒤 계획이나 장보기가 바뀌었어요. 새 초안을 만들까요?"
                )
            if kind == "shopping" and row["status"] == "draft":
                return "주간 계획을 먼저 승인해 주세요."
            if kind != "plan" and not _decode_needs(row["needs"]):
                return "담을 장보기 품목이 없어요."
            return "이미 처리됐거나 다른 계획으로 바뀌었어요."

    def approve_request(
        self,
        kind: WeeklyKind,
        draft_id: int,
        now: datetime,
        kakao: "KakaoNotices | None",
    ) -> tuple[bool, bool]:
        today = now.astimezone(KST).date()
        with self.store.transaction(write=True) as db:
            row = db.execute(
                "SELECT * FROM weekly_drafts WHERE id = ?", (draft_id,)
            ).fetchone()
            if row is None or self._expired(row, today):
                return False, False
            plan = kind != "shopping" and self._approve_plan(
                db, draft_id, today=today, kakao=kakao, approved_at=now
            )
            shopping = kind != "plan" and self._approve_shopping(
                db, draft_id, today=today
            )
            if plan and shopping:
                # The approval just queued a purchase card; it needs no second approval.
                db.execute(
                    "UPDATE weekly_notices SET state = 'failed' WHERE name = ? AND state = 'pending'",
                    (f"shopping:{draft_id}",),
                )
            return plan, shopping

    def notice_target(
        self, notice_id: int, today: date | None = None
    ) -> WeeklyTarget | None:
        with self.store.transaction() as db:
            notice = db.execute(
                "SELECT name FROM weekly_notices WHERE id = ?", (notice_id,)
            ).fetchone()
            if notice is None:
                return None
            name, _, raw_id = notice["name"].partition(":")
            kinds: dict[str, tuple[CardKind, ...]] = {
                "draft": ("plan",),
                "shopping": ("shopping",),
                "format-resend": ("plan", "shopping"),
                "format-resend-buttons": ("plan", "shopping"),
            }
            if name not in kinds or not raw_id.isascii() or not raw_id.isdecimal():
                return None
            row = db.execute(
                "SELECT * FROM weekly_drafts WHERE id = ?", (int(raw_id),)
            ).fetchone()
            if row is None or (today is not None and self._expired(row, today)):
                return None
            return next(
                (
                    WeeklyTarget(row["id"], kind)
                    for kind in kinds[name]
                    if self._eligible(db, row, kind)
                ),
                None,
            )

    def record_notice_message(self, message_id: int, target: WeeklyTarget) -> None:
        with self.store.transaction(write=True) as db:
            db.execute(
                "INSERT OR IGNORE INTO weekly_notice_messages VALUES (?, ?, ?)",
                (message_id, target.draft_id, target.kind),
            )

    def notice_message_target(self, message_id: int) -> WeeklyTarget | None:
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT draft_id, kind FROM weekly_notice_messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            return WeeklyTarget(row["draft_id"], row["kind"]) if row else None

    def approve_plan(
        self,
        draft_id: int,
        *,
        today: date | None = None,
        kakao: "KakaoNotices | None" = None,
        approved_at: datetime | None = None,
    ) -> bool:
        with self.store.transaction(write=True) as db:
            return self._approve_plan(
                db, draft_id, today=today, kakao=kakao, approved_at=approved_at
            )

    def _approve_plan(
        self,
        db: sqlite3.Connection,
        draft_id: int,
        *,
        today: date | None = None,
        kakao: "KakaoNotices | None" = None,
        approved_at: datetime | None = None,
    ) -> bool:
        row = db.execute(
            "SELECT * FROM weekly_drafts WHERE id = ? AND status = 'draft'",
            (draft_id,),
        ).fetchone()
        if row is None or row["base_revision"] != self._revision(db):
            return False
        plan = WeeklyPlan.model_validate_json(row["plan"])
        db.executemany(
            """
            INSERT INTO weekly_meal_slots(slot, day, draft_id, meal) VALUES (?, ?, ?, ?)
            ON CONFLICT(slot) DO UPDATE SET draft_id = excluded.draft_id, meal = excluded.meal
            """,
            [
                (meal.key, meal.day.isoformat(), draft_id, meal.model_dump_json())
                for meal in plan.meals
            ],
        )
        db.execute(
            "UPDATE weekly_drafts SET status = 'approved' WHERE id = ?", (draft_id,)
        )
        db.execute("UPDATE weekly_meta SET revision = revision + 1 WHERE id = 1")
        self._stock(
            db,
            json.loads(row["added_inventory"]),
            (today or datetime.now(KST).date()).isoformat(),
        )
        db.executemany(
            """
            UPDATE weekly_purchases SET needed_on = ?
            WHERE item = ? AND needed_on BETWEEN ? AND ?
            """,
            [
                (
                    need.needed_on.isoformat(),
                    normalized(need.name),
                    plan.start.isoformat(),
                    (plan.start + timedelta(days=6)).isoformat(),
                )
                for need in weekly_needs(plan, [])
            ],
        )
        needs = _decode_needs(row["needs"])
        confirm_needs = _decode_needs(row["confirm_needs"])
        if kakao is not None:
            kakao.queue_week(
                db,
                draft_id,
                plan,
                needs,
                approved_at or datetime.now(KST),
                confirm_needs=confirm_needs,
            )
        if needs or confirm_needs:
            self._outbox(
                db,
                f"shopping:{draft_id}",
                shopping_notice(draft_id, plan, needs, row["shopping"], confirm_needs),
            )
        self.store._log(
            db,
            f"{plan.start}:week",
            "weekly_plan_approved",
            {"meal_count": len(plan.meals)},
        )
        if summary := json.loads(row["change_summary"]):
            self.store._log(db, f"{plan.start}:week", "weekly_change_approved", summary)
        return True

    def approve_shopping(self, draft_id: int, *, today: date | None = None) -> bool:
        with self.store.transaction(write=True) as db:
            return self._approve_shopping(db, draft_id, today=today)

    def _approve_shopping(
        self, db: sqlite3.Connection, draft_id: int, *, today: date | None = None
    ) -> bool:
        row = db.execute(
            """
            SELECT * FROM weekly_drafts WHERE id = ? AND status = 'approved'
            AND shopping = 'pending'
            """,
            (draft_id,),
        ).fetchone()
        if row is None or not self._eligible(db, row, "shopping"):
            return False
        plan = WeeklyPlan.model_validate_json(row["plan"])
        needs = [Need.model_validate(item) for item in json.loads(row["needs"])]
        if not needs:
            return False
        self._stock(
            db,
            [need.name for need in needs],
            (today or datetime.now(KST).date()).isoformat(),
        )
        db.executemany(
            """
            INSERT INTO weekly_purchases(item, display_name, needed_on) VALUES (?, ?, ?)
            ON CONFLICT(item) DO UPDATE SET
                display_name = excluded.display_name,
                needed_on = min(weekly_purchases.needed_on, excluded.needed_on)
            """,
            [
                (normalized(need.name), need.name, need.needed_on.isoformat())
                for need in needs
            ],
        )
        db.execute(
            "UPDATE weekly_drafts SET shopping = 'approved' WHERE id = ?",
            (draft_id,),
        )
        db.execute("UPDATE weekly_meta SET revision = revision + 1 WHERE id = 1")
        self.store._log(
            db,
            f"{plan.start}:week",
            "weekly_shopping_approved",
            {"count": len(needs)},
        )
        return True

    def ask_sunday(self, now: datetime) -> None:
        local = now.astimezone(KST)
        if local.weekday() != 6 or local.time() < time(21):
            return
        start = local.date() + timedelta(days=1)
        due = datetime.combine(local.date(), time(21, 30), tzinfo=KST)
        with self.store.transaction(write=True) as db:
            row = db.execute(
                "INSERT OR IGNORE INTO weekly_questions(start, due_at) VALUES (?, ?) RETURNING start",
                (start.isoformat(), due.isoformat()),
            ).fetchone()
            if row is not None and local < due:
                self._outbox(
                    db,
                    f"question:{start}",
                    "**이번 주에 이미 정한 끼니가 있나요?**\n"
                    "정해 둔 끼니를 `주간 확정: 목요일 저녁 유부초밥`처럼 적어 주세요. "
                    "없다면 `주간 확정 없음`이라고 답해 주세요. 21:30까지 답이 없으면 초안을 만들어요.",
                )
            if row is not None:
                self.store._log(db, f"{start}:week", "weekly_question_prepared", {})

    def record_fixed_reply(
        self, now: datetime, fixed: dict[str, str], excluded: dict[str, str]
    ) -> bool:
        local = now.astimezone(KST)
        if local.weekday() != 6:
            return False
        start = local.date() + timedelta(days=1)
        with self.store.transaction(write=True) as db:
            row = db.execute(
                """
                UPDATE weekly_questions SET fixed = ?, excluded = ?, status = 'ready'
                WHERE start = ? AND status = 'waiting' AND due_at > ?
                RETURNING start
                """,
                (
                    json.dumps(fixed, ensure_ascii=False),
                    json.dumps(excluded, ensure_ascii=False),
                    start.isoformat(),
                    local.isoformat(),
                ),
            ).fetchone()
            return row is not None

    def take_question(self, now: datetime) -> WeeklyQuestion | None:
        local = now.astimezone(KST)
        lease = (local + timedelta(minutes=5)).isoformat()
        with self.store.transaction(write=True) as db:
            row = db.execute(
                """
                UPDATE weekly_questions SET status = 'generating', lease_until = ?
                WHERE start = (SELECT start FROM weekly_questions WHERE
                    status = 'ready' OR (status = 'waiting' AND due_at <= ?)
                    OR (status = 'generating' AND lease_until <= ?)
                    ORDER BY start LIMIT 1
                )
                RETURNING start, fixed, excluded
                """,
                (lease, local.isoformat(), local.isoformat()),
            ).fetchone()
            if row is None:
                return None
            return WeeklyQuestion(
                date.fromisoformat(row["start"]),
                json.loads(row["fixed"]),
                json.loads(row["excluded"]),
                lease,
            )

    def finish_question(
        self, question: WeeklyQuestion, succeeded: bool, *, retrying: bool = False
    ) -> None:
        with self.store.transaction(write=True) as db:
            db.execute(
                """
                UPDATE weekly_questions SET status = ?
                WHERE start = ? AND status = 'generating' AND lease_until = ?
                """,
                (
                    "done" if succeeded else ("retrying" if retrying else "failed"),
                    question.start.isoformat(),
                    question.lease_until,
                ),
            )
            if not succeeded and not retrying:
                self.store._log(
                    db,
                    f"{question.start}:week",
                    "held",
                    {
                        "source": "weekly_plan",
                        "reason": "주간 계획을 검증하지 못했어요.",
                    },
                )

    @staticmethod
    def finish_model_retry(db: sqlite3.Connection, start: str, *, ok: bool) -> None:
        db.execute(
            """
            UPDATE weekly_questions SET status = ?
            WHERE start = ? AND status IN ('generating', 'retrying')
            """,
            ("done" if ok else "failed", start),
        )

    def queue_model_failure(
        self, db: sqlite3.Connection, key: str, notice: str
    ) -> None:
        self._outbox(db, f"model-failure:{key}", notice)

    def take_notice(self) -> tuple[int, str] | None:
        with self.store.transaction(write=True) as db:
            row = db.execute(
                """
                UPDATE weekly_notices SET state = 'sending'
                WHERE id = (SELECT id FROM weekly_notices WHERE state = 'pending' ORDER BY id LIMIT 1)
                RETURNING id, content
                """
            ).fetchone()
        return (row["id"], row["content"]) if row is not None else None

    def finish_notice(self, notice_id: int, succeeded: bool) -> None:
        with self.store.transaction(write=True) as db:
            db.execute(
                "UPDATE weekly_notices SET state = ? WHERE id = ? AND state = 'sending'",
                ("sent" if succeeded else "failed", notice_id),
            )
