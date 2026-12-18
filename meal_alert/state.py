import json
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from .domain import MealEvent, MealProposal
from .household_updates import CLARIFICATION, HouseholdChange, HouseholdUpdates

Action = Literal[
    "accept", "alternate", "skip", "approve", "decline", "remember", "once"
]
MEAL_ACTIONS = frozenset(("accept", "alternate", "skip"))
SHOP_ACTIONS = frozenset(("approve", "decline"))
PREFERENCE_ACTIONS = frozenset(("remember", "once"))
BREAKFAST_REMINDER = "breakfast_reminder"
REMINDER_HELD = "아침 제안이 건너뛰어졌거나 다른 제안으로 바뀌었어요."

SCHEMA = """
CREATE TABLE IF NOT EXISTS slots (
    key TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY,
    slot TEXT NOT NULL REFERENCES slots(key),
    menu TEXT NOT NULL,
    payload TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'offered',
    shopping TEXT NOT NULL DEFAULT 'none'
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY,
    proposal_id INTEGER NOT NULL REFERENCES proposals(id),
    kind TEXT NOT NULL,
    nonce TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL DEFAULT 'pending',
    attempted_at TEXT,
    message_id INTEGER UNIQUE,
    UNIQUE(proposal_id, kind)
);
CREATE TABLE IF NOT EXISTS shopping_list (
    ingredient TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    needed_on TEXT NOT NULL,
    proposal_id INTEGER NOT NULL REFERENCES proposals(id)
);
CREATE TABLE IF NOT EXISTS trace (
    id INTEGER PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    event_key TEXT NOT NULL,
    action TEXT NOT NULL,
    details TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS correction_receipts (
    message_id INTEGER PRIMARY KEY,
    proposal_id INTEGER NOT NULL REFERENCES proposals(id)
);
CREATE TABLE IF NOT EXISTS household_requests (
    id INTEGER PRIMARY KEY,
    source_message_id INTEGER NOT NULL UNIQUE,
    payload TEXT NOT NULL,
    nonce TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL DEFAULT 'pending',
    attempted_at TEXT,
    message_id INTEGER UNIQUE,
    decision TEXT CHECK(decision IN ('confirm', 'reject')),
    applied_order INTEGER UNIQUE
);
CREATE TABLE IF NOT EXISTS preference_choices (
    proposal_id INTEGER PRIMARY KEY REFERENCES proposals(id),
    summary TEXT NOT NULL,
    decision TEXT CHECK(decision IN ('remember', 'once'))
);
"""


class Store:
    def __init__(self, path: Path):
        self.path = path
        with self.transaction() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _log(
        db: sqlite3.Connection, key: str, action: str, details: dict[str, Any]
    ) -> None:
        db.execute(
            "INSERT INTO trace(recorded_at, event_key, action, details) VALUES (?, ?, ?, ?)",
            (
                datetime.now(UTC).isoformat(),
                key,
                action,
                json.dumps(details, ensure_ascii=False),
            ),
        )

    def log(self, key: str, action: str, **details: Any) -> None:
        with self.transaction() as db:
            self._log(db, key, action, details)

    def claim_slot(self, event: MealEvent, *, mode: str) -> bool:
        with self.transaction(write=True) as db:
            result = db.execute("INSERT OR IGNORE INTO slots VALUES (?)", (event.key,))
            if result.rowcount:
                self._log(
                    db,
                    event.key,
                    "event_received",
                    {
                        "input": event.model_dump(mode="json"),
                        "mode": mode,
                    },
                )
            return result.rowcount == 1

    def queue_breakfast_reminder(
        self,
        when: datetime,
        *,
        mode: str,
        unavailable: str | None = None,
        approved_plan: dict[str, Any] | None = None,
    ) -> bool:
        expected = MealEvent.breakfast_for(when.date())
        key = f"{expected.key}-reminder"
        with self.transaction(write=True) as db:
            claimed = db.execute("INSERT OR IGNORE INTO slots VALUES (?)", (key,))
            if not claimed.rowcount:
                return False
            self._log(
                db,
                key,
                "breakfast_reminder_received",
                {
                    "scheduled_at": when.isoformat(),
                    "proposal_slot": expected.key,
                    "mode": mode,
                },
            )
            row = db.execute(
                """
                SELECT p.id, p.state, p.payload, o.state AS delivery_state
                FROM proposals p JOIN outbox o ON o.proposal_id = p.id AND o.kind = 'menu'
                WHERE p.slot = ? ORDER BY p.id DESC LIMIT 1
                """,
                (expected.key,),
            ).fetchone()
            reason = unavailable
            previous = json.loads(row["payload"]) if row is not None else {}
            weekly_alternate = bool(
                approved_plan is not None and previous.get("weekly_alternate")
            )
            if reason is None:
                if (
                    row is None
                    or (row["delivery_state"] != "sent" and not weekly_alternate)
                    or MealEvent.model_validate(previous["event"]) != expected
                ):
                    reason = "전날 22:00에 보낸 아침 제안이 없어요."
                elif row["state"] == "skipped" and not weekly_alternate:
                    reason = "전날 아침 제안에서 건너뛰기를 골랐어요."
                elif row["state"] not in ("offered", "accepted", "skipped"):
                    reason = REMINDER_HELD
            if reason is not None:
                self._log(
                    db, key, "held", {"reason": reason, "kind": BREAKFAST_REMINDER}
                )
                return False
            assert row is not None
            proposal_id = row["id"]
            if approved_plan is not None and any(
                previous.get(field) != approved_plan.get(field)
                for field in ("menu", "steps", "ingredients", "breakfast_backup")
            ):
                # The updated weekly plan already has approval. This record
                # is a reminder only and has no new proposal buttons.
                if not weekly_alternate:
                    db.execute(
                        "UPDATE proposals SET state = 'replaced' WHERE id = ?",
                        (proposal_id,),
                    )
                proposal_id = db.execute(
                    """
                    INSERT INTO proposals(slot, menu, payload, state) VALUES (?, ?, ?, 'accepted')
                    RETURNING id
                    """,
                    (
                        expected.key,
                        approved_plan["menu"],
                        json.dumps(approved_plan, ensure_ascii=False),
                    ),
                ).fetchone()["id"]
                self._log(db, key, "weekly_reminder_updated", {})
            self._queue(db, proposal_id, BREAKFAST_REMINDER)
            return True

    def proposal_state(self, proposal_id: int) -> str | None:
        with self.transaction() as db:
            row = db.execute(
                "SELECT state FROM proposals WHERE id = ?", (proposal_id,)
            ).fetchone()
        return row["state"] if row is not None else None

    def latest_proposal_state(self, slot: str) -> str | None:
        with self.transaction() as db:
            row = db.execute(
                """
                SELECT state, payload FROM proposals
                WHERE slot = ? ORDER BY id DESC LIMIT 1
                """,
                (slot,),
            ).fetchone()
        if row is None:
            return None
        if row["state"] == "skipped" and json.loads(row["payload"]).get(
            "weekly_alternate"
        ):
            return "offered"
        return row["state"]

    def previous(self, key: str) -> tuple[list[dict[str, str]], list[str], set[str]]:
        with self.transaction() as db:
            prior = db.execute("""
                SELECT menu, state FROM proposals
                WHERE state IN ('accepted', 'replaced', 'skipped')
                ORDER BY id DESC LIMIT 10
            """).fetchall()
            excluded = db.execute(
                "SELECT menu FROM proposals WHERE slot = ?", (key,)
            ).fetchall()
            declined = db.execute("""
                SELECT payload FROM proposals WHERE shopping = 'declined'
                ORDER BY id DESC LIMIT 5
            """).fetchall()
            active = db.execute("SELECT ingredient FROM shopping_list").fetchall()
        suppressed = {row["ingredient"] for row in active}
        for row in declined:
            suppressed.update(
                item["key"] for item in json.loads(row["payload"])["shopping_items"]
            )
        return (
            [dict(row) for row in prior],
            [row["menu"] for row in excluded],
            suppressed,
        )

    @staticmethod
    def _queue_household_response(
        db: sqlite3.Connection, source_message_id: int, payload: dict[str, Any]
    ) -> int | None:
        row = db.execute(
            """
            INSERT OR IGNORE INTO household_requests(source_message_id, payload, nonce)
            VALUES (?, ?, ?) RETURNING id
            """,
            (
                source_message_id,
                json.dumps(payload, ensure_ascii=False),
                uuid.uuid4().hex[:24],
            ),
        ).fetchone()
        return row["id"] if row is not None else None

    def queue_household_change(
        self, source_message_id: int, text: str, change: HouseholdChange
    ) -> bool:
        with self.transaction(write=True) as db:
            payload = asdict(change)
            request_id = self._queue_household_response(db, source_message_id, payload)
            if request_id is None:
                self._log(
                    db,
                    "household",
                    "household_input_duplicate",
                    {"source_message_id": source_message_id},
                )
                return False
            self._log(
                db,
                "household",
                "household_change_proposed",
                {"request_id": request_id, "input": text, "change": payload},
            )
            return True

    def queue_clarification(
        self, source_message_id: int, text: str, reference_id: int | None
    ) -> bool:
        with self.transaction(write=True) as db:
            if db.execute(
                "SELECT 1 FROM correction_receipts WHERE message_id = ?",
                (source_message_id,),
            ).fetchone():
                return False
            referenced = db.execute(
                "SELECT payload FROM household_requests WHERE message_id = ?",
                (reference_id,),
            ).fetchone()
            if (
                referenced
                and json.loads(referenced["payload"])["kind"] == "clarification"
            ):
                return False
            payload = {"kind": "clarification", "label": CLARIFICATION}
            request_id = self._queue_household_response(db, source_message_id, payload)
            if request_id is None:
                return False
            self._log(
                db,
                "household",
                "household_clarification_requested",
                {"request_id": request_id, "input": text},
            )
            return True

    def household_updates(self) -> HouseholdUpdates:
        with self.transaction() as db:
            rows = db.execute(
                "SELECT payload FROM household_requests WHERE decision = 'confirm' ORDER BY applied_order"
            ).fetchall()
        return HouseholdUpdates(
            [HouseholdChange(**json.loads(row["payload"])) for row in rows]
        )

    def answer_household_change(
        self, request_id: int, message_id: int, confirm: bool
    ) -> bool:
        with self.transaction(write=True) as db:
            row = db.execute(
                "SELECT payload, decision FROM household_requests WHERE id = ? AND message_id = ? AND state = 'sent'",
                (request_id, message_id),
            ).fetchone()
            if row is None:
                return False
            payload = json.loads(row["payload"])
            if payload["kind"] == "clarification":
                return False
            if row["decision"] is not None:
                self._log(
                    db,
                    "household",
                    "household_answer_duplicate",
                    {"request_id": request_id},
                )
                return False
            if confirm:
                db.execute(
                    """
                    UPDATE household_requests SET decision = 'confirm',
                    applied_order = (SELECT coalesce(max(applied_order), 0) + 1 FROM household_requests)
                    WHERE id = ?
                    """,
                    (request_id,),
                )
            else:
                db.execute(
                    "UPDATE household_requests SET decision = 'reject' WHERE id = ?",
                    (request_id,),
                )
            self._log(
                db,
                "household",
                "household_change_confirmed"
                if confirm
                else "household_change_rejected",
                {
                    "request_id": request_id,
                    "answer": "맞아요" if confirm else "아니에요",
                    "change": payload,
                },
            )
            return True

    def _take_household_delivery(self, db: sqlite3.Connection) -> dict[str, Any] | None:
        row = db.execute(
            "SELECT id, payload, nonce FROM household_requests WHERE state = 'pending' ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        db.execute(
            "UPDATE household_requests SET state = 'sending', attempted_at = ? WHERE id = ?",
            (datetime.now(UTC).isoformat(), row["id"]),
        )
        payload = json.loads(row["payload"])
        kind = "clarification" if payload["kind"] == "clarification" else "household"
        self._log(
            db,
            "household",
            "delivery_started",
            {"kind": kind, "request_id": row["id"]},
        )
        return {**dict(row), "kind": kind, "payload": payload}

    def preferences(self) -> list[str]:
        with self.transaction() as db:
            rows = db.execute("""
                SELECT summary FROM preference_choices
                WHERE decision = 'remember' GROUP BY summary ORDER BY MIN(proposal_id)
            """).fetchall()
        return [row["summary"] for row in rows]

    def claim_correction(
        self, reference_id: int, reply_id: int, text: str, *, today: date | None
    ) -> tuple[int, MealEvent, MealProposal] | None:
        with self.transaction(write=True) as db:
            row = db.execute(
                """
                SELECT p.id, p.payload FROM outbox o JOIN proposals p ON p.id = o.proposal_id
                WHERE o.message_id = ? AND o.kind IN ('menu', 'breakfast_reminder')
                AND o.state = 'sent'
                AND p.state = 'offered'
            """,
                (reference_id,),
            ).fetchone()
            if row is None:
                return None
            payload = json.loads(row["payload"])
            event = MealEvent.model_validate(payload["event"])
            if today is not None and event.meal_date < today:
                return None
            claimed = db.execute(
                "INSERT OR IGNORE INTO correction_receipts VALUES (?, ?)",
                (reply_id, row["id"]),
            )
            if not claimed.rowcount:
                return None
            original = MealProposal.model_validate(
                {
                    field: payload[field]
                    for field in MealProposal.model_fields
                    if field in payload
                }
            )
            self._log(
                db,
                event.key,
                "text_reply_received",
                {"proposal_id": row["id"], "reply_id": reply_id, "reply": text},
            )
            return row["id"], event, original

    @staticmethod
    def _queue(db: sqlite3.Connection, proposal_id: int, kind: str) -> None:
        db.execute(
            "INSERT INTO outbox(proposal_id, kind, nonce) VALUES (?, ?, ?)",
            (proposal_id, kind, uuid.uuid4().hex[:24]),
        )

    def publish(
        self,
        event: MealEvent,
        payload: dict[str, Any],
        *,
        replacing: int | None = None,
        message_id: int | None = None,
        corrected: bool = False,
    ) -> bool:
        with self.transaction(write=True) as db:
            if replacing is not None:
                row = self._open_action(db, replacing, message_id, "alternate")
                if row is None or row["slot"] != event.key:
                    return False
                db.execute(
                    "UPDATE proposals SET state = 'replaced' WHERE id = ?", (replacing,)
                )
                self._log(
                    db,
                    event.key,
                    "menu_replaced",
                    {"proposal_id": replacing, "menu": row["menu"]},
                )
            result = db.execute(
                "INSERT INTO proposals(slot, menu, payload) VALUES (?, ?, ?) RETURNING id",
                (event.key, payload["menu"], json.dumps(payload, ensure_ascii=False)),
            ).fetchone()
            proposal_id = result["id"]
            if preference := payload.get("preference"):
                db.execute(
                    "INSERT INTO preference_choices(proposal_id, summary) VALUES (?, ?)",
                    (proposal_id, preference),
                )
            self._queue(db, proposal_id, "menu")
            self._log(
                db,
                event.key,
                "proposal_prepared",
                {
                    "proposal_id": proposal_id,
                    "proposal": payload,
                },
            )
            if corrected:
                self._log(
                    db,
                    event.key,
                    "menu_revised",
                    {"proposal_id": proposal_id, "reason": payload["reason"]},
                )
            return True

    @staticmethod
    def _open_action(
        db: sqlite3.Connection, proposal_id: int, message_id: int | None, action: Action
    ) -> sqlite3.Row | None:
        if action in PREFERENCE_ACTIONS:
            return db.execute(
                """
                SELECT p.*, c.summary FROM proposals p
                JOIN outbox o ON o.proposal_id = p.id
                JOIN preference_choices c ON c.proposal_id = p.id
                WHERE p.id = ? AND o.message_id = ?
                AND o.kind IN ('menu', 'breakfast_reminder') AND o.state = 'sent'
                AND p.state IN ('offered', 'accepted', 'skipped') AND c.decision IS NULL
            """,
                (proposal_id, message_id),
            ).fetchone()
        shopping = action in SHOP_ACTIONS
        return db.execute(
            """
            SELECT p.* FROM proposals p JOIN outbox o ON o.proposal_id = p.id
            WHERE p.id = ? AND o.message_id = ? AND o.kind IN (?, ?) AND o.state = 'sent'
            AND p.state = ? AND p.shopping = ?
        """,
            (
                proposal_id,
                message_id,
                "shopping" if shopping else "menu",
                "shopping" if shopping else BREAKFAST_REMINDER,
                "accepted" if shopping else "offered",
                "asked" if shopping else "none",
            ),
        ).fetchone()

    def action_event(
        self, proposal_id: int, message_id: int, action: Action
    ) -> MealEvent | None:
        with self.transaction() as db:
            row = self._open_action(db, proposal_id, message_id, action)
        if row is None:
            return None
        return MealEvent.model_validate(json.loads(row["payload"])["event"])

    def menu_message_event(self, message_id: int) -> MealEvent | None:
        with self.transaction() as db:
            row = db.execute(
                """
                SELECT p.payload FROM proposals p JOIN outbox o ON p.id = o.proposal_id
                WHERE o.message_id = ? AND o.kind IN ('menu', 'breakfast_reminder')
                AND o.state = 'sent'
                """,
                (message_id,),
            ).fetchone()
        if row is None:
            return None
        return MealEvent.model_validate(json.loads(row["payload"])["event"])

    def answer(
        self,
        proposal_id: int,
        message_id: int,
        action: Action,
        *,
        approve_weekly_alternate: Callable[[sqlite3.Connection, dict[str, Any]], bool]
        | None = None,
    ) -> bool:
        with self.transaction(write=True) as db:
            row = self._open_action(db, proposal_id, message_id, action)
            if row is None:
                return False
            key = row["slot"]
            payload = json.loads(row["payload"])
            if action == "skip":
                db.execute(
                    "UPDATE proposals SET state = 'skipped' WHERE id = ?",
                    (proposal_id,),
                )
                self._log(
                    db,
                    key,
                    "held",
                    {"reason": "오늘은 안 해요", "proposal_id": proposal_id},
                )
            elif action == "accept":
                if payload.get("weekly_alternate") is not None and (
                    approve_weekly_alternate is None
                    or not approve_weekly_alternate(db, payload)
                ):
                    return False
                asks = bool(payload["shopping_items"])
                db.execute(
                    "UPDATE proposals SET state = 'accepted', shopping = ? WHERE id = ?",
                    ("asked" if asks else "none", proposal_id),
                )
                self._log(
                    db,
                    key,
                    "menu_accepted",
                    {"proposal_id": proposal_id, "menu": row["menu"]},
                )
                if asks:
                    self._queue(db, proposal_id, "shopping")
            elif action in SHOP_ACTIONS:
                approved = action == "approve"
                db.execute(
                    "UPDATE proposals SET shopping = ? WHERE id = ?",
                    ("approved" if approved else "declined", proposal_id),
                )
                if approved:
                    db.executemany(
                        """
                        INSERT INTO shopping_list(ingredient, display_name, needed_on, proposal_id)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(ingredient) DO UPDATE SET
                            needed_on = excluded.needed_on, proposal_id = excluded.proposal_id
                        WHERE excluded.needed_on < shopping_list.needed_on
                    """,
                        [
                            (item["key"], item["name"], item["needed_on"], proposal_id)
                            for item in payload["shopping_items"]
                        ],
                    )
                self._log(
                    db,
                    key,
                    "shopping_approved" if approved else "shopping_declined",
                    {
                        "proposal_id": proposal_id,
                        "items": payload["shopping_items"],
                        "reason": "사용자 승인"
                        if approved
                        else "사용자가 담지 않기로 선택",
                    },
                )
            elif action in PREFERENCE_ACTIONS:
                db.execute(
                    "UPDATE preference_choices SET decision = ? WHERE proposal_id = ?",
                    (action, proposal_id),
                )
                self._log(
                    db,
                    key,
                    "preference_remembered"
                    if action == "remember"
                    else "preference_declined",
                    {"proposal_id": proposal_id, "preference": row["summary"]},
                )
            else:
                return False
            return True

    def take_delivery(self) -> dict[str, Any] | None:
        with self.transaction(write=True) as db:
            row = db.execute("""
                SELECT o.*, p.slot, p.payload, p.state AS proposal_state,
                    EXISTS (
                        SELECT 1 FROM proposals previous
                        JOIN outbox original ON original.proposal_id = previous.id
                        WHERE previous.slot = p.slot AND previous.id < p.id
                        AND original.kind = 'menu' AND original.state = 'sent'
                    ) AS follows_sent_menu
                FROM outbox o
                JOIN proposals p on p.id = o.proposal_id
                WHERE o.state = 'pending' ORDER BY o.id LIMIT 1
            """).fetchone()
            if row is None:
                return self._take_household_delivery(db)
            db.execute(
                "UPDATE outbox SET state = 'sending', attempted_at = ? WHERE id = ?",
                (datetime.now(UTC).isoformat(), row["id"]),
            )
            key = (
                f"{row['slot']}-reminder"
                if row["kind"] == BREAKFAST_REMINDER
                else row["slot"]
            )
            self._log(
                db,
                key,
                "delivery_started",
                {
                    "kind": row["kind"],
                    "proposal_id": row["proposal_id"],
                },
            )
            return {
                **dict(row),
                "event_key": key,
                "payload": json.loads(row["payload"]),
            }

    def finish_delivery(
        self, delivery: dict[str, Any], message_id: int | None, error: str | None = None
    ) -> None:
        with self.transaction(write=True) as db:
            if delivery["kind"] in ("household", "clarification"):
                result = db.execute(
                    "UPDATE household_requests SET state = ?, message_id = ? WHERE id = ? AND state = 'sending'",
                    (
                        "sent" if message_id is not None else "failed",
                        message_id,
                        delivery["id"],
                    ),
                )
                if result.rowcount:
                    self._log(
                        db,
                        "household",
                        "delivered" if message_id is not None else "held",
                        {
                            "kind": delivery["kind"],
                            "request_id": delivery["id"],
                            **(
                                {"message_id": message_id}
                                if message_id is not None
                                else {"reason": error}
                            ),
                        },
                    )
                return
            result = db.execute(
                "UPDATE outbox SET state = ?, message_id = ? WHERE id = ? AND state = 'sending'",
                (
                    "sent" if message_id is not None else "failed",
                    message_id,
                    delivery["id"],
                ),
            )
            if result.rowcount:
                self._log(
                    db,
                    delivery["event_key"],
                    "delivered" if message_id is not None else "held",
                    {
                        "kind": delivery["kind"],
                        "proposal_id": delivery["proposal_id"],
                        **(
                            {"message_id": message_id}
                            if message_id is not None
                            else {"reason": error}
                        ),
                    },
                )

    def hold_interrupted_deliveries(self) -> None:
        cutoff = (datetime.now(UTC) - timedelta(minutes=2)).isoformat()
        with self.transaction(write=True) as db:
            requests = db.execute(
                """
                UPDATE household_requests SET state = 'failed'
                WHERE state = 'sending' AND attempted_at < ? RETURNING id, payload
                """,
                (cutoff,),
            ).fetchall()
            for request in requests:
                self._log(
                    db,
                    "household",
                    "held",
                    {
                        "kind": "clarification"
                        if json.loads(request["payload"])["kind"] == "clarification"
                        else "household",
                        "request_id": request["id"],
                        "reason": "확인 질문 발송 중 중단되어 자동으로 다시 보내지 않았어요.",
                    },
                )
            rows = db.execute(
                """
                UPDATE outbox SET state = 'failed'
                WHERE state = 'sending' AND attempted_at < ?
                RETURNING kind, proposal_id
            """,
                (cutoff,),
            ).fetchall()
            for row in rows:
                proposal = db.execute(
                    "SELECT slot FROM proposals WHERE id = ?", (row["proposal_id"],)
                ).fetchone()
                self._log(
                    db,
                    f"{proposal['slot']}-reminder"
                    if row["kind"] == BREAKFAST_REMINDER
                    else proposal["slot"],
                    "held",
                    {
                        "kind": row["kind"],
                        "proposal_id": row["proposal_id"],
                        "reason": "이전 발송 중 프로세스가 중단됐어요. 중복을 막기 위해 자동으로 다시 보내지 않았어요.",
                    },
                )

    def audit(self) -> list[dict[str, Any]]:
        with self.transaction() as db:
            rows = db.execute("SELECT * FROM trace ORDER BY id").fetchall()
        return [{**dict(row), "details": json.loads(row["details"])} for row in rows]

    def shopping(self) -> list[dict[str, str]]:
        with self.transaction() as db:
            has_weekly = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'weekly_purchases'"
            ).fetchone()
            if has_weekly:
                rows = db.execute("""
                    SELECT display_name AS name, needed_on FROM (
                        SELECT ingredient AS item, display_name, needed_on FROM shopping_list
                        WHERE ingredient NOT IN (SELECT item FROM weekly_purchases)
                        UNION ALL
                        SELECT item, display_name, needed_on FROM weekly_purchases
                    ) ORDER BY needed_on, item
                """).fetchall()
            else:
                rows = db.execute("""
                    SELECT display_name AS name, needed_on FROM shopping_list ORDER BY needed_on, ingredient
                """).fetchall()
        return [dict(row) for row in rows]
