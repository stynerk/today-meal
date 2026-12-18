import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any

from langchain_core.language_models import BaseChatModel

from .domain import MealEvent
from .langsmith_replay import (
    LIVE_MODEL_CASES,
    SUBMISSION_CASES,
    share_submission_replays,
    validate_opt_in,
)
from .replay import CORRECTION_SAMPLE, SAMPLE, run_replay
from .replay_household import TEXT_SILENCE, run_household_replay
from .replay_weekly_traces import (
    WEEKLY_CASES,
    WeeklyCase,
    WeeklyReplayError,
    render_weekly_markdown,
    run_weekly_trace,
)
from .state import Store

DEFAULT_OUTPUT = Path(__file__).resolve().parent.parent / "docs/reference/replay-traces"
SCHEDULED_AT = datetime.fromisoformat("2026-12-14T17:30:00+09:00")
PLANNED_MEAL = {
    "date": SCHEDULED_AT.date().isoformat(),
    "meal": "dinner",
    "reason": "가상 일정에 버섯죽으로 저녁 식사가 이미 정해져 있었어요.",
}
# These are the reviewed, synthetic fixture contents. Normalize line endings
# when reading so the same checkout can regenerate on different platforms.
FIXTURE_DIGESTS = {
    SAMPLE: "7cab6aea0dfb9b8ce160d682cd1cffc736139d4e14fe02b5f83554232f350851",
    CORRECTION_SAMPLE: "32e923d31a5d41c8e5a5ecdc82b424e74b5e52771bd96f47d4d27690c288e502",
}


class ExportError(Exception):
    """The requested submission records could not be safely generated."""


@dataclass(frozen=True)
class Case:
    slug: str
    scenario: str
    summary: str
    decisions: tuple[str, ...]
    notifications: tuple[str, ...]
    shopping_count: int = 0


LEGACY_CASES = (
    Case(
        "01-action",
        "no-shopping",
        "17시 30분 저녁 이벤트를 받아 가상 재고로 감자 수프를 제안했고, 사용자가 ‘이대로 할게요’를 선택해 메뉴를 확정했습니다.",
        ("menu_accepted",),
        ("menu",),
    ),
    Case(
        "02-shopping-approved",
        "approve",
        "17시 30분 저녁 제안의 장보기 질문에 가상 사용자가 승인해, 필요한 우유를 장보기 목록에 추가했습니다.",
        ("menu_accepted", "shopping_approved"),
        ("menu", "shopping"),
        1,
    ),
    Case(
        "03-shopping-declined",
        "decline",
        "17시 30분 저녁 제안의 장보기 질문에 가상 사용자가 거절해, 필요한 우유를 장보기 목록에 추가하지 않았습니다.",
        ("menu_accepted", "shopping_declined"),
        ("menu", "shopping"),
    ),
    Case(
        "04-deferred",
        "skip",
        "17시 30분 저녁 제안에 가상 사용자가 ‘오늘은 안 해요’라고 답해, 이번 끼니를 보류하고 후속 알림을 보내지 않았습니다.",
        ("held",),
        ("menu",),
    ),
    Case(
        "05-silence",
        "planned-silence",
        "17시 30분 저녁 이벤트를 받았지만 가상 일정에 버섯죽이 이미 정해져 있어, 메뉴를 추천하거나 알림을 보내지 않았습니다.",
        ("held",),
        (),
    ),
    Case(
        "06-preference",
        "correction-remember",
        "글 답장과 ‘기억하기’ 승인으로 확인한 취향을 반영해, 22시에 브로콜리를 별도 접시에 담는 다음 날 아침 메뉴를 제안했습니다.",
        ("text_reply_received", "menu_revised", "preference_remembered"),
        ("menu", "menu", "menu"),
    ),
    Case(
        "07-text-planned-silence",
        TEXT_SILENCE,
        "가상 사용자가 글로 알려 준 저녁 일정을 ‘맞아요’로 확인한 뒤, 17시 30분 이벤트에서 도구 호출과 제안 발송을 생략했습니다.",
        ("household_change_proposed", "household_change_confirmed", "held"),
        ("household",),
    ),
)

CASES = (*LEGACY_CASES, *WEEKLY_CASES)

RESPONSE_LABELS = {
    "menu_accepted": "이대로 할게요",
    "shopping_approved": "장보기 목록에 담기",
    "shopping_declined": "담지 않기",
    "preference_remembered": "기억하기",
}


def reviewed_fixture(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if hashlib.sha256(text.encode("utf-8")).hexdigest() != FIXTURE_DIGESTS[path]:
        raise ExportError(
            "가상 입력이 검토된 내용과 다릅니다. 제출용 기록을 만들지 않았습니다."
        )
    return json.loads(text)


def trace_entry(row: dict[str, Any]) -> dict[str, Any]:
    # Keep the order from SQLite, replacing the elapsed wall-clock timestamp
    # with the sequence number. The input event still has its scheduled KST time.
    details = dict(row["details"])
    response = RESPONSE_LABELS.get(row["action"])
    if row["action"] == "held" and details.get("reason") == "오늘은 안 해요":
        response = details["reason"]
    if response:
        details["synthetic_user_response"] = response
    if row["action"] == "shopping_approved":
        details["reason"] = "가상 사용자가 장보기 추가를 승인했습니다."
    if row["action"] == "shopping_declined":
        details["reason"] = "가상 사용자가 장보기 추가를 거절했습니다."
    return {
        "sequence": row["id"],
        "event_key": row["event_key"],
        "action": row["action"],
        "details": details,
    }


def verify_case(
    case: Case, trace: list[dict[str, Any]], shopping: list[dict[str, str]]
) -> None:
    decisions = tuple(
        row["action"]
        for row in trace
        if row["action"]
        in {
            *RESPONSE_LABELS,
            "held",
            "text_reply_received",
            "menu_revised",
            "household_change_proposed",
            "household_change_confirmed",
        }
    )
    notifications = tuple(
        row["details"]["kind"] for row in trace if row["action"] == "delivered"
    )
    if (
        decisions != case.decisions
        or notifications != case.notifications
        or len(shopping) != case.shopping_count
    ):
        raise ExportError(f"{case.slug} 사례의 재생 결과가 예상과 다릅니다.")
    if case.scenario == "planned-silence" and (
        [row["action"] for row in trace] != ["event_received", "held"]
        or trace[-1]["details"]
        != {"source": "skip_meals", "reason": PLANNED_MEAL["reason"]}
    ):
        raise ExportError(
            "이미 정한 끼니가 도구 호출이나 발송 없이 보류되지 않았습니다."
        )
    if case.scenario == TEXT_SILENCE and (
        [row["action"] for row in trace]
        != [
            "household_change_proposed",
            "delivery_started",
            "delivered",
            "household_change_confirmed",
            "event_received",
            "held",
        ]
        or trace[-1]["details"].get("source") != "confirmed_planned_meal"
    ):
        raise ExportError(
            "글로 확인한 저녁 일정이 읽기나 제안 발송 없이 보류되지 않았습니다."
        )
    if case.scenario == "correction-remember":
        preference = next(
            row["details"]["preference"]
            for row in trace
            if row["action"] == "preference_remembered"
        )
        following = [row for row in trace if row["event_key"] != trace[0]["event_key"]]
        read = next(
            (
                row["details"]["result"]
                for row in following
                if row["details"].get("tool") == "read_household"
            ),
            None,
        )
        if read is None or preference not in read["preferences"]:
            raise ExportError("기억한 취향이 다음 끼니의 읽기 결과에 없습니다.")
        steps = [
            step
            for row in following
            if row["action"] == "proposal_prepared"
            for step in row["details"]["proposal"]["steps"]
        ]
        if not any("브로콜리" in step and "별도 접시" in step for step in steps):
            raise ExportError("다음 끼니의 조리법에 저장한 취향이 반영되지 않았습니다.")


def describe(action: str, details: dict[str, Any]) -> str:
    response = details.get("synthetic_user_response")
    if action == "event_received":
        event = details["input"]
        meal = "저녁" if event["meal"] == "dinner" else "아침"
        return f"{event['scheduled_at']}에 {event['meal_date']} {meal} 이벤트를 받았습니다."
    if action == "tool_called":
        tool = details["tool"]
        if not (result := details.get("result")):
            return f"`{tool}` 구조화 결과를 검증했습니다."
        inventory = result["inventory"]
        present = ", ".join(inventory["confirmed"] + inventory["freezer"]) or "없음"
        uncertain = ", ".join(inventory["uncertain"]) or "없음"
        preferences = " / ".join(result["preferences"]) or "없음"
        feedback = (
            ", ".join(
                f"{item['menu']} ({item['state']})"
                for item in result["recent_feedback"]
            )
            or "없음"
        )
        return (
            f"`{tool}` 도구에서 확인된 재고({present}), 추정 재고({uncertain}), "
            f"취향({preferences}), 최근 메뉴 반응({feedback})을 읽었습니다."
        )
    if action == "proposal_prepared":
        proposal = details["proposal"]
        steps = " → ".join(proposal["steps"])
        available = ", ".join(proposal["available"]) or "없음"
        missing = ", ".join(proposal["missing"]) or "없음"
        return (
            f"**{proposal['menu']}** 메뉴를 제안했습니다. 판단 이유는 “{proposal['reason']}”입니다. "
            f"있는 재료: {available} / 살 재료: {missing}. 조리 순서는 {steps}"
        )
    if action == "delivered":
        kind = {
            "menu": "메뉴 제안",
            "shopping": "장보기 승인 질문",
            "household": "일정 확인 질문",
        }[details["kind"]]
        return f"{kind}을 모의 발송했습니다."
    if action == "text_reply_received":
        return f"가상 사용자 답장 “{details['reply']}”를 받았습니다."
    if action == "menu_revised":
        return f"글 답장을 반영해 메뉴를 수정했습니다. 판단 이유는 “{details['reason']}”입니다."
    if action == "household_change_proposed":
        return f"가상 사용자 글 “{details['input']}”을 받아 “{details['change']['label']}”라고 물었습니다."
    if action == "household_change_confirmed":
        return f"가상 사용자가 ‘{details['answer']}’라고 답해 일정을 저장했습니다."
    if action == "held":
        if details.get("source") == "confirmed_planned_meal":
            return f"글로 확인한 저녁 일정에 따라 제안 발송을 보류했습니다. {details['reason']}"
        return (
            f"‘{response}’ 응답으로 이번 끼니를 보류했습니다."
            if response
            else f"`skip_meals`에 따라 알림을 보류했습니다. {details['reason']}"
        )
    if action == "menu_accepted":
        return f"가상 사용자가 ‘{response}’를 선택했습니다."
    if action in ("shopping_approved", "shopping_declined"):
        items = ", ".join(item["name"] for item in details["items"])
        return f"가상 사용자가 ‘{response}’를 선택했습니다. 대상은 {items}입니다."
    if action == "preference_remembered":
        return f"가상 사용자가 ‘{response}’를 선택해 “{details['preference']}” 취향을 기억했습니다."
    return ""


def render_markdown(case: Case, report: dict[str, Any]) -> str:
    lines = [
        case.summary,
        "",
        "가상 일정의 사전 결정을 로컬에서 확인한 기록입니다."
        if case.scenario == "planned-silence"
        else "가상 사용자가 글로 일정을 알리고 확인 버튼을 누른 재생 기록입니다."
        if case.scenario == TEXT_SILENCE
        else "가상 입력으로 재생한 기록입니다. Deep Agents 흐름은 로컬에서 실행하고 모델 응답과 Discord 발송을 모의 처리했습니다.",
        "",
        "## 실행 순서",
        "",
    ]
    for entry in report["trace"]:
        if step := describe(entry["action"], entry["details"]):
            lines.append(f"- {step}")
    if case.scenario == "planned-silence":
        lines.append(
            "- `read_household` 읽기 도구 0회, 모델 호출 0회, 모의 발송 0건입니다."
        )
    if case.scenario == TEXT_SILENCE:
        lines.append(
            "- 17시 30분 이벤트에서 `read_household` 0회, 모델 호출 0회, 메뉴 발송 0건입니다."
        )
    shopping = report["shopping_list"]
    items = ", ".join(item["name"] for item in shopping) or "없음"
    lines += [
        "",
        "## 결과",
        "",
        f"- 모의 발송 {len(case.notifications)}건, 장보기 목록 추가 {len(shopping)}건 ({items}).",
        f"- 같은 기록의 [JSON]({case.slug}.json).",
    ]
    return "\n".join(lines) + "\n"


async def build_report(
    case: Case | WeeklyCase, directory: Path, *, live_model: BaseChatModel | None = None
) -> dict[str, Any]:
    if isinstance(case, WeeklyCase):
        household = directory / "synthetic-household.json"
        household.write_text(
            json.dumps(reviewed_fixture(SAMPLE), ensure_ascii=False), encoding="utf-8"
        )
        store = Store(directory / "replay.sqlite3")
        try:
            result = await run_weekly_trace(
                case, store, household, live_model=live_model
            )
        except WeeklyReplayError as exc:
            raise ExportError(f"{case.slug} · {exc}") from None
        return {
            "case": case.slug,
            "summary": case.summary,
            **result,
            "trace": [trace_entry(row) for row in store.audit()],
        }

    event = MealEvent.matching(SCHEDULED_AT)
    if event is None:
        raise ExportError("제출용 재생 시각이 유효하지 않습니다.")
    sample = CORRECTION_SAMPLE if case.scenario == "correction-remember" else SAMPLE
    fixture = reviewed_fixture(sample)
    if case.scenario == "planned-silence":
        fixture["skip_meals"] = [PLANNED_MEAL]
    household = directory / "synthetic-household.json"
    household.write_text(json.dumps(fixture, ensure_ascii=False), encoding="utf-8")
    store = Store(directory / "replay.sqlite3")
    replay = run_household_replay if case.scenario == TEXT_SILENCE else run_replay
    if await replay(
        event, case.scenario, store, household=household, emit=lambda _: None
    ):
        raise ExportError(f"{case.slug} 사례 재생이 실패했습니다.")
    trace = [trace_entry(row) for row in store.audit()]
    shopping = store.shopping()
    verify_case(case, trace, shopping)
    return {
        "case": case.slug,
        "summary": case.summary,
        "source": "synthetic-replay",
        "discord": "simulated",
        "model": "not-called"
        if case.scenario in ("planned-silence", TEXT_SILENCE)
        else "synthetic-response",
        "planned_meals": fixture["skip_meals"]
        if case.scenario == "planned-silence"
        else [],
        "trace": trace,
        "shopping_list": shopping,
    }


async def export_traces(
    output_dir: Path, *, langsmith: bool = False
) -> list[tuple[str, str]]:
    key = validate_opt_in() if langsmith else None
    if output_dir.is_symlink():
        raise ExportError("출력 폴더는 심볼릭 링크를 사용할 수 없습니다.")
    reports = []
    with TemporaryDirectory(prefix="meal-traces-") as root:
        for case in CASES:
            directory = Path(root) / case.slug
            directory.mkdir()
            reports.append((case, await build_report(case, directory)))

    files = {
        output_dir / f"{case.slug}.{suffix}": content
        for case, report in reports
        for suffix, content in (
            (
                "md",
                render_weekly_markdown(case, report)
                if isinstance(case, WeeklyCase)
                else render_markdown(case, report),
            ),
            ("json", json.dumps(report, ensure_ascii=False, indent=2) + "\n"),
        )
    }
    if any(
        path.is_symlink() or (path.exists() and not path.is_file()) for path in files
    ):
        raise ExportError(
            "출력 파일 경로에 심볼릭 링크나 일반 파일이 아닌 항목이 있습니다."
        )
    output_dir.mkdir(parents=True, exist_ok=True)
    for path, content in files.items():
        with NamedTemporaryFile(dir=output_dir, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(content.encode("utf-8"))
                stream.close()
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)

    if key is None:
        return []

    cases = {case.slug: case for case, _ in reports if case.slug in SUBMISSION_CASES}
    # Preserve the complete local alternative even if authenticated tracing fails.
    with TemporaryDirectory(prefix="meal-smith-replay-") as root:

        async def replay_case(name: str) -> dict[str, Any]:
            directory = Path(root) / name
            directory.mkdir()
            return await build_report(cases[name], directory)

        return await share_submission_replays(tuple(cases), key, replay_case)


async def export_live_model_traces(
    model: BaseChatModel, key: str, names: tuple[str, ...] = LIVE_MODEL_CASES
) -> list[tuple[str, str]]:
    cases = {case.slug: case for case in WEEKLY_CASES if case.slug in LIVE_MODEL_CASES}
    with TemporaryDirectory(prefix="meal-smith-live-") as root:

        async def replay_case(name: str) -> dict[str, Any]:
            directory = Path(root) / name
            directory.mkdir()
            return await build_report(cases[name], directory, live_model=model)

        return await share_submission_replays(names, key, replay_case, live_model=True)
