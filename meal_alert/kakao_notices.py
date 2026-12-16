"""Queue and trace Kakao notifications independently of Discord delivery."""

import json
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from time import monotonic
from typing import Literal
from urllib.parse import urlsplit

from .domain import KST, Need
from .kakao_self import KakaoError
from .state import Store
from .weekly_plan import PlannedMeal, WeeklyPlan

Recipient = Literal["owner", "spouse"]
RECIPIENTS: tuple[Recipient, ...] = ("owner", "spouse")
Send = Callable[[str, str], None]
SCHEMA = """
CREATE TABLE IF NOT EXISTS kakao_events (
    key TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS kakao_outbox (
    id INTEGER PRIMARY KEY,
    event TEXT NOT NULL REFERENCES kakao_events(key),
    recipient TEXT NOT NULL,
    content TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    attempted_at TEXT,
    state TEXT NOT NULL DEFAULT 'pending',
    UNIQUE(event, recipient)
);
"""


def validate_board_url(value: str) -> str:
    url = urlsplit(value)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or any(ch.isspace() for ch in value)
        or "\\" in value
        or url.port not in (None, 443)
    ):
        raise ValueError("카카오 버튼에 사용할 노션 보드 HTTPS 주소를 확인하세요.")
    return value


def text_parts(lines: Sequence[str]) -> list[str]:
    parts: list[str] = []
    message = ""
    length = 0
    for row in lines:
        # Keep complete lines together where possible. Discord accepts longer text than Kakao.
        line_length = len(row.encode("utf-16-le")) // 2
        if message and length + 1 + line_length > 200:
            parts.append(message)
            message, length = "", 0
        for char in ("\n" if message else "") + row:
            units = 2 if ord(char) > 0xFFFF else 1
            if length + units > 200:
                parts.append(message)
                message, length = "", 0
            message += char
            length += units
    if message:
        parts.append(message)
    return parts


def weekly_text(plan: WeeklyPlan, needs: list[Need], today: date) -> list[str]:
    end = plan.start + timedelta(days=6)
    lines = [f"주간 식단 승인 · {plan.start:%m-%d}~{end:%m-%d}"]
    for meal in sorted(
        plan.meals, key=lambda item: (item.day, item.meal != "breakfast")
    ):
        label = "아침" if meal.meal == "breakfast" else "저녁"
        lines.append(f"{meal.day:%m-%d} {label} · {meal.menu or '건너뜀'}")
    buys = [f"- {need.name}" for need in needs if need.needed_on <= today]
    lines.extend(["오늘 살 것", *(buys or ["없어요"])])
    return lines


def meal_text(meal: PlannedMeal, at: datetime) -> list[str]:
    proposal = meal.proposal
    if proposal is None:
        raise ValueError("조리 정보가 담긴 승인 계획이 필요해요.")
    label = "아침" if meal.meal == "breakfast" else "저녁"
    return [
        f"{meal.day:%m-%d} {label} · {proposal.menu}",
        f"{at:%H:%M} 알림 · 조리 {proposal.minutes}분",
        *(f"{index}. {step}" for index, step in enumerate(proposal.steps, 1)),
    ]


def meal_key(event_key: str, at: datetime) -> str:
    return f"{event_key}:{at:%H%M}:kakao"


@dataclass(frozen=True)
class KakaoFailure:
    stage: Literal["send", "refresh"]

    @property
    def discord_text(self) -> str:
        what = "토큰을 갱신" if self.stage == "refresh" else "알림을 발송"
        return f"카카오톡 {what}하지 못해 해당 알림을 건너뛰었어요."


class KakaoNotices:
    def __init__(
        self,
        store: Store,
        board_url: str,
        sender: Send,
        *,
        replay_spouse: Send | None = None,
    ):
        self.store = store
        self.board_url = validate_board_url(board_url)
        self._sender = sender
        self._replay_spouse = replay_spouse
        with store.transaction() as db:
            db.executescript(SCHEMA)

    def _queue(
        self,
        db: sqlite3.Connection,
        event: str,
        lines: Sequence[str],
        recipients: tuple[Recipient, ...],
        reason: str | None,
        expires_at: datetime,
    ) -> None:
        if not db.execute(
            "INSERT OR IGNORE INTO kakao_events VALUES (?)", (event,)
        ).rowcount:
            return
        content = text_parts(lines)
        for recipient in RECIPIENTS:
            if recipient not in recipients:
                self.store._log(
                    db,
                    event,
                    "kakao_skipped",
                    {
                        "recipient": recipient,
                        "reason": reason or "해당 끼니의 담당자가 아니에요.",
                    },
                )
            elif recipient == "spouse" and self._replay_spouse is None:
                self.store._log(
                    db,
                    event,
                    "kakao_skipped",
                    {
                        "recipient": recipient,
                        "reason": "배우자 알림은 가상 재생에서만 보내요.",
                    },
                )
            else:
                db.execute(
                    "INSERT INTO kakao_outbox(event, recipient, content, expires_at) VALUES (?, ?, ?, ?)",
                    (
                        event,
                        recipient,
                        json.dumps(content, ensure_ascii=False),
                        expires_at.isoformat(),
                    ),
                )

    def queue_week(
        self,
        db: sqlite3.Connection,
        draft_id: int,
        plan: WeeklyPlan,
        needs: list[Need],
        approved_at: datetime,
    ) -> None:
        self._queue(
            db,
            f"{plan.start}:week:{draft_id}:kakao",
            weekly_text(plan, needs, approved_at.date()),
            RECIPIENTS,
            None,
            approved_at + timedelta(minutes=30),
        )

    def queue_meal(
        self,
        event_key: str,
        at: datetime,
        planned: PlannedMeal | None,
        recipients: tuple[Recipient, ...],
        reason: str | None,
    ) -> None:
        with self.store.transaction(write=True) as db:
            self._queue(
                db,
                meal_key(event_key, at),
                meal_text(planned, at) if planned and recipients else [],
                recipients,
                reason,
                at + timedelta(minutes=5),
            )

    def meal_recorded(self, event_key: str, at: datetime) -> bool:
        with self.store.transaction() as db:
            return (
                db.execute(
                    "SELECT 1 FROM kakao_events WHERE key = ?",
                    (meal_key(event_key, at),),
                ).fetchone()
                is not None
            )

    def deliver_one(self, now: datetime | None = None) -> bool | KakaoFailure:
        now = (now or datetime.now(KST)).astimezone(KST)
        with self.store.transaction(write=True) as db:
            for expired in db.execute(
                """
                UPDATE kakao_outbox SET state = 'skipped'
                WHERE (state = 'pending' AND expires_at <= ?)
                   OR (state = 'sending' AND attempted_at <= ?)
                RETURNING event, recipient, attempted_at
                """,
                (now.isoformat(), (now - timedelta(minutes=2)).isoformat()),
            ).fetchall():
                reason = (
                    "발송 결과가 확인되지 않아 다시 보내지 않았어요."
                    if expired["attempted_at"]
                    else "예약 발송 시간이 지나 건너뛰었어요."
                )
                self.store._log(
                    db,
                    expired["event"],
                    "kakao_skipped",
                    {
                        "recipient": expired["recipient"],
                        "reason": reason,
                    },
                )
            row = db.execute(
                """
                UPDATE kakao_outbox SET state = 'sending', attempted_at = ?
                WHERE id = (SELECT id FROM kakao_outbox WHERE state = 'pending' ORDER BY id LIMIT 1)
                RETURNING id, event, recipient, content
                """,
                (now.isoformat(),),
            ).fetchone()
            if row is None:
                return False
            self.store._log(
                db,
                row["event"],
                "kakao_delivery_started",
                {"recipient": row["recipient"]},
            )
        recipient = row["recipient"]
        content = json.loads(row["content"])
        sender = self._sender if recipient == "owner" else self._replay_spouse
        result: bool | KakaoFailure = True
        sent: list[str] = []
        if sender is not None:
            try:
                deadline = monotonic() + 45
                for part in content:
                    if monotonic() >= deadline:
                        raise KakaoError("send")
                    sender(part, self.board_url)
                    sent.append(part)
            except KakaoError as exc:
                result = KakaoFailure(exc.stage)
        with self.store.transaction(write=True) as db:
            db.execute(
                "UPDATE kakao_outbox SET state = ? WHERE id = ?",
                (
                    "skipped"
                    if sender is None or isinstance(result, KakaoFailure)
                    else "sent",
                    row["id"],
                ),
            )
            details = {
                "recipient": recipient,
                "sent": sent,
                "board_link_included": bool(sent),
            }
            if sender is None:
                self.store._log(
                    db,
                    row["event"],
                    "kakao_skipped",
                    {
                        **details,
                        "reason": "배우자 알림은 가상 재생에서만 보내요.",
                    },
                )
            elif isinstance(result, KakaoFailure):
                self.store._log(
                    db,
                    row["event"],
                    "kakao_failed",
                    {
                        **details,
                        "reason": result.stage,
                        "parts_skipped": len(content) - len(sent),
                    },
                )
            else:
                self.store._log(db, row["event"], "kakao_sent", details)
        return result
