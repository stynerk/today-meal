"""Persist one delayed retry per generation event."""

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .model_failures import FailureKind
from .state import Store

RETRY_DELAY = timedelta(seconds=90)
ATTEMPT_LEASE = timedelta(minutes=45)
SCHEMA = """
CREATE TABLE IF NOT EXISTS model_retries (
    event_key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    due_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    failure_kind TEXT,
    claimed_at TEXT
);
"""


@dataclass(frozen=True)
class ModelRetry:
    key: str
    payload: dict[str, Any]
    claimed_at: str
    interrupted: bool


class ModelRetries:
    def __init__(self, store: Store):
        self.store = store
        with store.transaction() as db:
            db.executescript(SCHEMA)

    def state(self, key: str) -> str | None:
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT state FROM model_retries WHERE event_key = ?", (key,)
            ).fetchone()
        return row["state"] if row is not None else None

    def pending_at(self, key: str) -> datetime | None:
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT due_at FROM model_retries WHERE event_key = ? AND state = 'pending'",
                (key,),
            ).fetchone()
        return datetime.fromisoformat(row["due_at"]) if row is not None else None

    def begin_week(self, key: str, now: datetime) -> str | None:
        expires = (now.astimezone(UTC) + ATTEMPT_LEASE).isoformat()
        with self.store.transaction(write=True) as db:
            row = db.execute(
                """
                INSERT INTO model_retries(event_key, payload, due_at, state)
                VALUES (?, '{}', ?, 'initial')
                ON CONFLICT(event_key) DO UPDATE SET due_at = excluded.due_at
                WHERE state = 'initial' AND model_retries.due_at <= ?
                """,
                (key, expires, now.astimezone(UTC).isoformat()),
            )
            return expires if row.rowcount else None

    def reopen_failed(self, key: str) -> bool:
        """Let a person-run command start a fresh attempt after a terminal failure."""
        with self.store.transaction(write=True) as db:
            removed = db.execute(
                "DELETE FROM model_retries WHERE event_key = ? AND state = 'failed'",
                (key,),
            ).rowcount
            if removed:
                self.store._log(db, key, "model_retry_reopened", {})
        return bool(removed)

    def end_week_start(self, key: str, lease: str) -> None:
        with self.store.transaction(write=True) as db:
            db.execute(
                "DELETE FROM model_retries WHERE event_key = ? AND state = 'initial' AND due_at = ?",
                (key, lease),
            )

    def schedule(
        self, key: str, payload: dict[str, Any], kind: FailureKind, failed_at: datetime
    ) -> datetime | None:
        due_at = failed_at.astimezone(UTC) + RETRY_DELAY
        with self.store.transaction(write=True) as db:
            inserted = db.execute(
                """
                INSERT INTO model_retries(event_key, payload, due_at, failure_kind)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(event_key) DO UPDATE SET payload = excluded.payload,
                    due_at = excluded.due_at, failure_kind = excluded.failure_kind, state = 'pending'
                WHERE state = 'initial'
                """,
                (
                    key,
                    json.dumps(payload, ensure_ascii=False),
                    due_at.isoformat(),
                    kind,
                ),
            ).rowcount
            if not inserted:
                return None
            self.store._log(db, key, "model_retry_scheduled", {"failure_kind": kind})
        return due_at

    def claim(self, now: datetime, key: str | None = None) -> ModelRetry | None:
        local = now.astimezone(UTC)
        claimed_at = local.isoformat()
        with self.store.transaction(write=True) as db:
            row = db.execute(
                """
                SELECT event_key, payload, state FROM model_retries
                WHERE (? IS NULL OR event_key = ?) AND (
                    (state = 'pending' AND due_at <= ?)
                    OR (state IN ('running', 'recovering') AND claimed_at <= ?)
                )
                ORDER BY due_at, event_key LIMIT 1
                """,
                (key, key, claimed_at, (local - ATTEMPT_LEASE).isoformat()),
            ).fetchone()
            if row is None:
                return None
            interrupted = row["state"] != "pending"
            db.execute(
                "UPDATE model_retries SET state = ?, claimed_at = ? WHERE event_key = ?",
                (
                    "recovering" if interrupted else "running",
                    claimed_at,
                    row["event_key"],
                ),
            )
            if not interrupted:
                self.store._log(db, row["event_key"], "model_retry_started", {})
            return ModelRetry(
                row["event_key"], json.loads(row["payload"]), claimed_at, interrupted
            )

    def finish(
        self,
        db: sqlite3.Connection,
        retry: ModelRetry,
        kind: FailureKind | None,
        *,
        expired: bool = False,
    ) -> bool:
        settled = db.execute(
            """
            UPDATE model_retries SET state = ?, payload = '{}', failure_kind = ?
            WHERE event_key = ? AND claimed_at = ? AND state IN ('running', 'recovering')
            """,
            (
                "failed" if kind or expired else "done",
                kind,
                retry.key,
                retry.claimed_at,
            ),
        ).rowcount
        if not settled:
            return False
        action = (
            "model_retry_expired"
            if expired
            else ("model_retry_failed" if kind else "model_retry_finished")
        )
        self.store._log(db, retry.key, action, {"failure_kind": kind} if kind else {})
        return True
