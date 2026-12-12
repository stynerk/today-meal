import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from .domain import MealEvent

Action = Literal["accept", "alternate", "skip", "approve", "decline"]
MEAL_ACTIONS = frozenset(("accept", "alternate", "skip"))
SHOP_ACTIONS = frozenset(("approve", "decline"))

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
            return True

    @staticmethod
    def _open_action(
        db: sqlite3.Connection, proposal_id: int, message_id: int | None, action: Action
    ) -> sqlite3.Row | None:
        shopping = action in SHOP_ACTIONS
        return db.execute(
            """
            SELECT p.* FROM proposals p JOIN outbox o ON o.proposal_id = p.id
            WHERE p.id = ? AND o.message_id = ? AND o.kind = ? AND o.state = 'sent'
            AND p.state = ? AND p.shopping = ?
        """,
            (
                proposal_id,
                message_id,
                "shopping" if shopping else "menu",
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

    def answer(self, proposal_id: int, message_id: int, action: Action) -> bool:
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
                        "reason": "HJ 승인" if approved else "HJ가 담지 않기로 선택",
                    },
                )
            else:
                return False
            return True

    def take_delivery(self) -> dict[str, Any] | None:
        with self.transaction(write=True) as db:
            row = db.execute("""
                SELECT o.*, p.slot, p.payload FROM outbox o
                JOIN proposals p on p.id = o.proposal_id
                WHERE o.state = 'pending' ORDER BY o.id LIMIT 1
            """).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE outbox SET state = 'sending', attempted_at = ? WHERE id = ?",
                (datetime.now(UTC).isoformat(), row["id"]),
            )
            self._log(
                db,
                row["slot"],
                "delivery_started",
                {
                    "kind": row["kind"],
                    "proposal_id": row["proposal_id"],
                },
            )
            return {**dict(row), "payload": json.loads(row["payload"])}

    def finish_delivery(
        self, delivery: dict[str, Any], message_id: int | None, error: str | None = None
    ) -> None:
        with self.transaction(write=True) as db:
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
                    delivery["slot"],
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
                    proposal["slot"],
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
            rows = db.execute("""
                SELECT display_name AS name, needed_on FROM shopping_list ORDER BY needed_on, ingredient
            """).fetchall()
        return [dict(row) for row in rows]
