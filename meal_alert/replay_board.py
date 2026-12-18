"""Replay board writes, human updates, and notification decisions locally."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_OID, uuid5

from .domain import KST, MealEvent
from .notion_board import BoardComment, BoardRow, NotionBoardError
from .recipe_links import recipe_url
from .service import MealService
from .state import Store
from .weekly_plan import WeeklyPlan, replay_weekly_model


def synthetic_id(label: str) -> str:
    return str(uuid5(NAMESPACE_OID, label))


class ReplayBoard:
    def __init__(self) -> None:
        self.rows: dict[str, BoardRow] = {}
        self.unavailable = False

    def sync_plan(
        self,
        plan: WeeklyPlan,
        *,
        previous: WeeklyPlan | None = None,
        shopping: Mapping[str, str] | None = None,
        alternates: frozenset[str] = frozenset(),
    ) -> None:
        for meal in plan.meals:
            proposal = meal.proposal
            existing = self.rows.get(meal.key)
            if existing is not None and meal.key in alternates:
                self.rows[meal.key] = replace(
                    existing,
                    menu=meal.menu or "외식",
                    status="변경",
                    minutes=proposal.minutes if proposal else None,
                    steps="\n".join(proposal.steps) if proposal else "",
                    recipe_link=recipe_url(meal.menu) if meal.menu else None,
                    shopping=False,
                    shopping_items=(shopping or {}).get(meal.key, ""),
                )
                continue
            self.rows.setdefault(
                meal.key,
                BoardRow(
                    key=meal.key,
                    page_id=synthetic_id(meal.key),
                    menu=meal.menu or "외식",
                    status="계획" if proposal else "확정",
                    owner="미정",
                    reactions={},
                    shopping=False,
                    comments=(),
                    minutes=proposal.minutes if proposal else None,
                    steps="\n".join(proposal.steps) if proposal else "",
                    recipe_link=recipe_url(meal.menu) if meal.menu else None,
                    shopping_items=(shopping or {}).get(meal.key, ""),
                ),
            )

    def read_board(
        self, *, since: date | None = None, through: date | None = None
    ) -> list[BoardRow]:
        if self.unavailable:
            raise NotionBoardError()
        return [
            row
            for row in self.rows.values()
            if (since is None or row.key[:10] >= since.isoformat())
            and (through is None or row.key[:10] <= through.isoformat())
        ]


def run_board_replay(store: Store, household: Path) -> int:
    start = date(2026, 12, 21)
    now = datetime(2026, 12, 20, 21, 45, tzinfo=KST)
    member = synthetic_id("board-replay-member")
    adapter = ReplayBoard()
    service = MealService(
        store,
        household,
        lambda _event, _alternate: replay_weekly_model(start),
        mode="replay",
        weekly_mode=True,
        board=adapter,
        board_members=(member,),
    )
    draft_id, plan = service.create_weekly_draft(start)
    if not service.weekly.approve_plan(draft_id, today=now.date()):
        return 1
    board = service.board
    assert board is not None
    board.poll(now)
    if len(adapter.rows) != 14:
        return 1
    first_day = f"{start}:dinner"
    next_day = f"{start + timedelta(days=1)}:dinner"
    if not (
        adapter.rows[first_day].recipe_link and adapter.rows[first_day].shopping_items
    ):
        return 1
    adapter.rows[first_day] = replace(
        adapter.rows[first_day],
        owner="배우자",
        shopping=True,
        comments=(
            BoardComment(
                id=synthetic_id("feedback"), text="둘째는 안 먹었어", author_id=member
            ),
            BoardComment(
                id=synthetic_id("unclear"), text="그건 다시 얘기하자", author_id=member
            ),
        ),
    )
    adapter.rows[next_day] = replace(adapter.rows[next_day], status="외식")
    board.poll(now + timedelta(minutes=5))
    if not board.inventory(start) or not board.feedback(start + timedelta(days=7)):
        return 1

    for day in (start, start + timedelta(days=1)):
        event = MealEvent.matching(
            datetime(day.year, day.month, day.day, 17, 30, tzinfo=KST)
        )
        assert event is not None
        if service.scheduled(event):
            return 1
    held = [row for row in store.audit() if row["action"] == "held"]
    if sum(row["details"].get("source") == "board" for row in held) != 2:
        return 1
    adapter.unavailable = True
    board.poll(now + timedelta(minutes=10))
    board.poll(now + timedelta(minutes=15))
    if not board.inventory(start) or not board.feedback(start + timedelta(days=7)):
        return 1
    notices = []
    while notice := board.take_notice():
        notice_id, message = notice
        notices.append(message)
        board.finish_notice(notice_id, True)
    if len(notices) != 2:
        return 1
    next_start = start + timedelta(days=7)
    _, next_plan = service.create_weekly_draft(
        next_start, model=replay_weekly_model(next_start)
    )
    if len(next_plan.meals) != 14:
        return 1
    print(f"가상 노션 보드에 {len(plan.meals)}끼니를 쓰고 칸과 댓글을 다시 읽었어요.")
    print("담당·외식으로 알림을 쉬었고 반응·장보기 체크를 읽었어요.")
    print("보드 오류 뒤에도 마지막 값을 사용해 다음 주 초안을 만들었어요.")
    for message in notices:
        print(message)
    return 0
