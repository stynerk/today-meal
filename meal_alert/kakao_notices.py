"""Queue and trace Kakao notifications independently of Discord delivery."""

import json
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from time import monotonic
from typing import Literal
from urllib.parse import urlsplit

from .domain import KST, Need
from .kakao_cards import CardMeal, KakaoCard, RecipeImage, recipe_image
from .kakao_self import KakaoError, KakaoSelf, RecipeButtons
from .recipe_links import recipe_url
from .state import Store
from .weekly_messages import (
    date_heading,
    meal_display_name,
    plan_days,
    shopping_by_meal,
    shopping_item_label,
    shopping_totals,
)
from .weekly_plan import PlannedMeal, WeeklyPlan

Recipient = Literal["owner", "spouse"]
RECIPIENTS: tuple[Recipient, ...] = ("owner", "spouse")
Send = Callable[[str, str, RecipeButtons], None]
SendTemplate = Callable[[int, dict[str, str]], None]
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


def text_parts(lines: Sequence[str], *, limit: int = 200) -> list[str]:
    parts: list[str] = []
    message = ""
    length = 0
    for row in lines:
        # Keep complete lines together where possible. Discord accepts longer text than Kakao.
        line_length = len(row.encode("utf-16-le")) // 2
        if message and length + 1 + line_length > limit:
            parts.append(message)
            message, length = "", 0
        for char in ("\n" if message else "") + row:
            units = 2 if ord(char) > 0xFFFF else 1
            if length + units > limit:
                parts.append(message)
                message, length = "", 0
            message += char
            length += units
    if message:
        parts.append(message)
    return parts


@dataclass(frozen=True)
class KakaoPart:
    text: str
    recipes: RecipeButtons = ()


@dataclass(frozen=True)
class KakaoDelivery:
    fallback: list[KakaoPart]
    card: KakaoCard | None = None
    extra: tuple[KakaoPart, ...] = ()


def date_parts(
    heading: str, lines: Sequence[str], recipes: RecipeButtons = ()
) -> list[KakaoPart]:
    limit = 200 - len(heading.encode("utf-16-le")) // 2 - 1
    return [
        KakaoPart(f"{heading}\n{part}", recipes if index == 0 else ())
        for index, part in enumerate(text_parts(lines, limit=limit))
    ]


def weekly_deliveries(
    plan: WeeklyPlan,
    needs: list[Need],
    today: date,
    *,
    confirm_needs: Sequence[Need] = (),
) -> list[KakaoDelivery]:
    end = plan.start + timedelta(days=6)
    by_meal = shopping_by_meal(plan, needs)
    deliveries = [
        KakaoDelivery(
            [
                KakaoPart(
                    f"주간 식단 승인 · {date_heading(plan.start)} ~ {date_heading(end)}"
                )
            ]
        )
    ]
    for day, meals in plan_days(plan):
        lines = []
        shopping_lines = []
        recipes = []
        card_meals = []
        for meal in meals:
            label = "아침" if meal.meal == "breakfast" else "저녁"
            menu = meal_display_name(meal)
            detail = (
                f" · {meal.proposal.minutes}분"
                if meal.proposal
                else (" · 확정" if meal.fixed_menu else "")
            )
            lines.append(f"- [{label}] {menu}{detail}")
            link = recipe_url(meal.menu) if meal.menu else ""
            card_meals.append(CardMeal(f"[{label}] {menu}", link))
            if link:
                recipes.append((f"{label} 레시피", link))
            if groceries := by_meal.get(meal.key):
                shopping_lines.extend(
                    f"- [{label}] 살 재료 · {shopping_item_label(need)} · {need.needed_on:%m-%d}까지"
                    for need in groceries
                )
        heading = date_heading(day)
        deliveries.append(
            KakaoDelivery(
                date_parts(heading, [*lines, *shopping_lines], tuple(recipes)),
                KakaoCard(day.isoformat(), tuple(card_meals)),
                tuple(date_parts(heading, shopping_lines)),
            )
        )
    totals = shopping_totals(needs, by_meal)
    buys_today = [
        shopping_item_label(need) for need in totals if need.needed_on <= today
    ]
    deliveries.extend(
        [
            KakaoDelivery(
                date_parts("오늘 살 것", [", ".join(buys_today) or "없어요"])
            ),
            KakaoDelivery(
                date_parts(
                    "한 번에 살 목록",
                    [", ".join(map(shopping_item_label, totals)) or "없어요"],
                )
            ),
        ]
    )
    if confirm_needs:
        deliveries.append(
            KakaoDelivery(
                date_parts(
                    "집에 있나요?", [", ".join(need.name for need in confirm_needs)]
                )
            )
        )
    return deliveries


def weekly_parts(
    plan: WeeklyPlan,
    needs: list[Need],
    today: date,
    *,
    confirm_needs: Sequence[Need] = (),
) -> list[KakaoPart]:
    return [
        part
        for delivery in weekly_deliveries(
            plan, needs, today, confirm_needs=confirm_needs
        )
        for part in delivery.fallback
    ]


def meal_text(meal: PlannedMeal, at: datetime) -> list[str]:
    proposal = meal.proposal
    if proposal is None:
        raise ValueError("조리 정보가 담긴 승인 계획이 필요해요.")
    label = "아침" if meal.meal == "breakfast" else "저녁"
    return [
        f"{date_heading(meal.day)} [{label}] {proposal.menu}",
        f"{at:%H:%M} 알림 · 조리 {proposal.minutes}분",
        *(f"{index}. {step}" for index, step in enumerate(proposal.steps, 1)),
    ]


def meal_delivery(meal: PlannedMeal, at: datetime) -> KakaoDelivery:
    lines = meal_text(meal, at)
    assert meal.proposal is not None  # meal_text requires a proposal.
    label = "아침" if meal.meal == "breakfast" else "저녁"
    link = recipe_url(meal.proposal.menu)
    return KakaoDelivery(
        date_parts(lines[0], lines[1:], (("레시피", link),)),
        KakaoCard(
            meal.day.isoformat(), (CardMeal(f"[{label}] {meal.proposal.menu}", link),)
        ),
    )


def decode_deliveries(content: str) -> list[KakaoDelivery]:
    def decode_part(part: str | dict) -> KakaoPart:
        if isinstance(part, str):
            return KakaoPart(part)
        return KakaoPart(part["text"], tuple(map(tuple, part["recipes"])))

    deliveries = []
    for item in json.loads(content):
        if isinstance(item, str) or "fallback" not in item:
            deliveries.append(KakaoDelivery([decode_part(item)]))
            continue
        card = item["card"]
        deliveries.append(
            KakaoDelivery(
                [decode_part(part) for part in item["fallback"]],
                KakaoCard(
                    card["day"], tuple(CardMeal(**meal) for meal in card["meals"])
                )
                if card
                else None,
                tuple(decode_part(part) for part in item["extra"]),
            )
        )
    return deliveries


def meal_key(event_key: str, at: datetime) -> str:
    return f"{event_key}:{at.astimezone(KST):%H%M}:kakao"


@dataclass(frozen=True)
class KakaoFailure:
    stage: Literal["send", "refresh"]
    discord_fallback: bool = True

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
        template: tuple[int, SendTemplate] | None = None,
        image_for: RecipeImage = recipe_image,
    ):
        self.store = store
        self.board_url = validate_board_url(board_url)
        self._sender = sender
        self._replay_spouse = replay_spouse
        self._template = template
        self._image_for = image_for
        with store.transaction() as db:
            db.executescript(SCHEMA)

    @classmethod
    def for_self(
        cls, store: Store, board_url: str, sender: KakaoSelf
    ) -> "KakaoNotices":
        template = (
            (sender.template_id, sender.send_template)
            if sender.template_id is not None
            else None
        )
        return cls(store, board_url, sender.send, template=template)

    def _queue(
        self,
        db: sqlite3.Connection,
        event: str,
        deliveries: Sequence[KakaoDelivery],
        recipients: tuple[Recipient, ...],
        reason: str | None,
        expires_at: datetime,
    ) -> None:
        if not db.execute(
            "INSERT OR IGNORE INTO kakao_events VALUES (?)", (event,)
        ).rowcount:
            return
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
                        json.dumps(
                            (
                                [asdict(delivery) for delivery in deliveries]
                                if recipient == "owner" and self._template is not None
                                else [
                                    asdict(part)
                                    for delivery in deliveries
                                    for part in delivery.fallback
                                ]
                            ),
                            ensure_ascii=False,
                        ),
                        expires_at.astimezone(KST).isoformat(),
                    ),
                )

    def queue_week(
        self,
        db: sqlite3.Connection,
        draft_id: int,
        plan: WeeklyPlan,
        needs: list[Need],
        approved_at: datetime,
        *,
        confirm_needs: Sequence[Need] = (),
    ) -> None:
        self._queue(
            db,
            f"{plan.start}:week:{draft_id}:kakao",
            weekly_deliveries(
                plan,
                needs,
                approved_at.astimezone(KST).date(),
                confirm_needs=confirm_needs,
            ),
            RECIPIENTS,
            None,
            approved_at + timedelta(minutes=30),
        )

    def queue_model_failure(
        self, db: sqlite3.Connection, key: str, notice: str, queued_at: datetime
    ) -> None:
        self._queue(
            db,
            f"{key}:model-failure:kakao",
            [KakaoDelivery([KakaoPart(notice)])],
            ("owner",),
            "실패 안내는 본인에게만 보내요.",
            queued_at.astimezone(KST) + timedelta(minutes=30),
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
                [meal_delivery(planned, at.astimezone(KST))]
                if planned and recipients
                else [],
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
        deliveries = decode_deliveries(row["content"])
        sender = self._sender if recipient == "owner" else self._replay_spouse
        result: bool | KakaoFailure = True
        sent: list[str] = []
        cards: list[tuple[str, dict]] = []
        parts_skipped = sum(len(delivery.fallback) for delivery in deliveries)
        template = self._template if recipient == "owner" else None
        if sender is not None:
            try:
                deadline = monotonic() + 45
                for delivery in deliveries:
                    if monotonic() >= deadline:
                        raise KakaoError("send")
                    parts: Sequence[KakaoPart] = delivery.fallback
                    card_failed = False
                    if delivery.card is not None and template is not None:
                        template_id, send_template = template
                        args = delivery.card.arguments(self.board_url, self._image_for)
                        details = {
                            "template_id": template_id,
                            "argument_names": sorted(args),
                            "image_used": any(
                                value
                                for key, value in args.items()
                                if key.startswith("img")
                            ),
                        }
                        try:
                            send_template(template_id, args)
                        except KakaoError:
                            card_failed = True
                            cards.append(("kakao_card_failed", details))
                        else:
                            cards.append(("kakao_card_sent", details))
                            parts = delivery.extra
                            parts_skipped += len(parts) - len(delivery.fallback)
                    for index, part in enumerate(parts):
                        # Always try the first fallback message for a rejected card.
                        if (not card_failed or index > 0) and monotonic() >= deadline:
                            raise KakaoError("send")
                        sender(part.text, self.board_url, part.recipes)
                        sent.append(part.text)
                        parts_skipped -= 1
            except KakaoError as exc:
                result = KakaoFailure(
                    exc.stage,
                    discord_fallback=not row["event"].endswith(":model-failure:kakao"),
                )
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
            for action, card_details in cards:
                self.store._log(db, row["event"], action, card_details)
            details = {
                "recipient": recipient,
                "sent": sent,
                "board_link_included": bool(
                    sent or any(action == "kakao_card_sent" for action, _ in cards)
                ),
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
                        "parts_skipped": parts_skipped,
                    },
                )
            else:
                self.store._log(db, row["event"], "kakao_sent", details)
        return result
