import argparse
import asyncio
import json
import logging
import os
import re
import sqlite3
from datetime import date, datetime
from pathlib import Path
from time import sleep
from typing import Any

import discord
from langchain.chat_models import init_chat_model
from langsmith import tracing_context

from .decision import DecisionError
from .discord_bot import MealBot
from .domain import KST, Household, MealEvent, breakfast_reminder_at
from .eval_runner import DEFAULT_EVAL_OUTPUT, run_evaluation
from .export_traces import (
    CASES,
    DEFAULT_OUTPUT,
    ExportError,
    export_live_model_traces,
    export_traces,
)
from .kakao_login import KakaoLoginError, kakao_login
from .kakao_notices import KakaoNotices, validate_board_url
from .kakao_self import KakaoError, KakaoSelf, read_values
from .langsmith_replay import (
    LIVE_MODEL_CASES,
    LIVE_MODEL_SUFFIX,
    LangSmithReplayError,
    validate_opt_in,
)
from .model_setup import adapt_model
from .notion_board import NotionBoard, NotionBoardError
from .replay import (
    CORRECTION_SAMPLE,
    CORRECTION_SCENARIOS,
    REMINDER_SCENARIOS,
    SAMPLE,
    SCENARIOS,
    run_reminder_replay,
    run_replay,
)
from .replay_board import run_board_replay
from .replay_household import HOUSEHOLD_SCENARIO, run_household_replay
from .replay_kakao import CARD_SCENARIOS, run_kakao_replay
from .replay_model_failure import run_model_failure_replay
from .service import WEEKLY_FAILURE_NOTICE, MealService
from .state import Store
from .trial_draft import trial_draft
from .weekly_changes import WeeklyChangeError, propose_weekly_change, shopping_changes
from .weekly_pantry import weekly_pantry
from .weekly_plan import WeeklyMealKind, replay_weekly_model, weekly_needs
from .weekly_store import WeeklyStore


class ConfigurationError(Exception):
    """The requested runtime is missing required local configuration."""


def external_path(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if any((ancestor / ".git").exists() for ancestor in (resolved, *resolved.parents)):
        raise ConfigurationError(
            "데이터 경로는 Git 저장소와 작업 트리 바깥에 있어야 합니다."
        )
    return resolved


def parse_id(name: str) -> int:
    value = os.environ.get(name, "").strip()
    if not value.isdecimal() or not 0 < int(value) < 1 << 63:
        raise ConfigurationError(f"{name}에 올바른 Discord ID를 설정하세요.")
    return int(value)


def configured_model() -> str:
    model = os.environ.get("MEAL_MODEL", "").strip()
    provider = model.partition(":")[0]
    keys = {
        "openai": "OPENAI_API_KEY",
        "anthropic": "ANTHROPIC_API_KEY",
        "google_genai": "GOOGLE_API_KEY",
    }
    if provider not in keys or not model.partition(":")[2].strip():
        raise ConfigurationError(
            "MEAL_MODEL에 openai:, anthropic: 또는 google_genai: 모델을 지정하세요."
        )
    key = keys[provider]
    if not os.environ.get(key, "").strip():
        raise ConfigurationError(f"모델 인증 환경변수 없음: {key}")
    return model


def initial_model_attempts(name: str) -> int:
    # Gemini's SDK counts the initial attempt, unlike OpenAI and Anthropic.
    return 1 if name.startswith("google_genai:") else 0


def config() -> tuple[str, int, int, str]:
    required = (
        "DISCORD_BOT_TOKEN",
        "DISCORD_CHANNEL_ID",
        "DISCORD_OWNER_ID",
        "MEAL_MODEL",
    )
    missing = [name for name in required if not os.environ.get(name, "").strip()]
    if missing:
        raise ConfigurationError("필수 환경변수 없음: " + ", ".join(missing))
    model = configured_model()
    return (
        os.environ["DISCORD_BOT_TOKEN"],
        parse_id("DISCORD_CHANNEL_ID"),
        parse_id("DISCORD_OWNER_ID"),
        model,
    )


def configure_private_permissions() -> None:
    os.umask(0o077)


def configured_board() -> NotionBoard | None:
    token = os.environ.get("NOTION_TOKEN", "").strip()
    data_source_id = os.environ.get("NOTION_DATA_SOURCE_ID", "").strip()
    if not token and not data_source_id:
        return None
    if not token or not data_source_id:
        raise ConfigurationError(
            "NOTION_TOKEN과 NOTION_DATA_SOURCE_ID를 함께 설정하세요."
        )
    try:
        return NotionBoard(token, data_source_id)
    except NotionBoardError:
        raise ConfigurationError("노션 보드의 데이터 소스 ID를 확인하세요.") from None


def read_household(data_dir: Path) -> Path:
    path = external_path(data_dir / "household.json")
    try:
        Household.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigurationError(
            "데이터 디렉터리의 household.json을 읽거나 검증하지 못했습니다."
        ) from exc
    return path


def configured_kakao(
    board: NotionBoard | None, *, check: bool = False
) -> tuple[KakaoSelf, str] | None:
    env_file = os.environ.get("KAKAO_ENV_FILE", "").strip()
    board_url = os.environ.get("KAKAO_BOARD_URL", "").strip()
    if not (env_file or board_url):
        return None
    if not env_file or not board_url or board is None:
        raise ConfigurationError(
            "카카오 .env 경로, 노션 보드 주소와 노션 연결을 확인하세요."
        )
    path = Path(env_file).expanduser()
    try:
        if path.is_symlink():
            raise ValueError
        path = external_path(path)
        _, values = read_values(path, require_auth=check)
        raw_template = values.get("KAKAO_TEMPLATE_ID", "")
        template_id = (
            int(raw_template)
            if 0 < len(raw_template) <= 19
            and raw_template.isascii()
            and raw_template.isdecimal()
            else None
        )
        if raw_template and not (template_id and template_id < 2**63):
            if check:
                raise ConfigurationError("카카오 템플릿 번호를 확인하세요.")
            template_id = None
        return KakaoSelf(path, template_id=template_id), validate_board_url(board_url)
    except (OSError, ValueError):
        raise ConfigurationError(
            "카카오 비공개 .env 경로·권한과 노션 HTTPS 주소를 확인하세요."
        ) from None


def kakao_env_path() -> Path:
    env_file = os.environ.get("KAKAO_ENV_FILE", "").strip()
    if not env_file:
        raise ConfigurationError(
            "KAKAO_ENV_FILE에 카카오 비공개 .env 경로를 지정하세요."
        )
    path = Path(env_file).expanduser()
    try:
        if path.is_symlink():
            raise ValueError
        return external_path(path)
    except (ConfigurationError, OSError, ValueError):
        raise ConfigurationError(
            "카카오 비공개 .env는 저장소 밖의 일반 파일이어야 합니다."
        ) from None


def run_kakao_login(test_send: bool) -> int:
    path = kakao_env_path()
    board_url = os.environ.get("KAKAO_BOARD_URL", "").strip()
    if test_send:
        try:
            board_url = validate_board_url(board_url)
        except ValueError:
            raise ConfigurationError(
                "시험 발송에는 KAKAO_BOARD_URL(노션 보드 HTTPS 주소)이 필요합니다."
            ) from None
    try:
        kakao_login(path)
    except KakaoLoginError as exc:
        raise ConfigurationError(str(exc)) from None
    if test_send:
        try:
            KakaoSelf(path).send("식단 알리미 카카오 연결 시험이에요.", board_url)
        except KakaoError:
            print("토큰은 저장했지만 시험 메시지를 보내지 못했어요.")
            return 1
        print("본인 카카오톡으로 시험 메시지를 보냈어요.")
    return 0


def print_json(lines: list[dict[str, Any]]) -> None:
    for line in lines:
        print(json.dumps(line, ensure_ascii=False))


async def replay(
    when: datetime,
    scenario: str,
    data_dir: Path,
) -> int:
    if scenario in REMINDER_SCENARIOS:
        reminder_at = breakfast_reminder_at(when)
        if reminder_at is None:
            raise ConfigurationError(
                "아침 리마인드 재생 시각은 한국 시간 07:30이어야 합니다."
            )
        store = Store(external_path(data_dir / "replay.sqlite3"))
        return await run_reminder_replay(reminder_at, scenario, store, emit=print)
    event = MealEvent.matching(when)
    if event is None:
        raise ConfigurationError(
            "제안 재생 시각은 한국 시간 17:30 또는 22:00이어야 합니다."
        )
    path = external_path(data_dir / "replay.sqlite3")
    store = Store(path)
    if scenario == HOUSEHOLD_SCENARIO:
        return await run_household_replay(
            event, scenario, store, household=SAMPLE, emit=print
        )
    return await run_replay(
        event,
        scenario,
        store,
        household=CORRECTION_SAMPLE if scenario in CORRECTION_SCENARIOS else SAMPLE,
        emit=print,
    )


def fixed_meals(values: list[str], meal: WeeklyMealKind) -> dict[str, str]:
    meals = {}
    label = "아침" if meal == "breakfast" else "저녁"
    for value in values:
        day_text, separator, menu = value.partition("=")
        try:
            day = date.fromisoformat(day_text)
        except ValueError as exc:
            raise ConfigurationError(
                f"확정 {label}은 YYYY-MM-DD=메뉴로 입력하세요."
            ) from exc
        key = f"{day}:{meal}"
        title = menu.strip()
        if (
            not separator
            or not (1 <= len(title) <= 40)
            or title != " ".join(title.split())
        ):
            raise ConfigurationError(
                f"확정 {label}은 YYYY-MM-DD=메뉴 한 줄로 입력하세요."
            )
        if key in meals and meals[key] != title:
            raise ConfigurationError(
                f"같은 날짜에 두 가지 확정 {label}을 지정할 수 없어요."
            )
        meals[key] = title
    return meals


def run_weekly_plan(args: argparse.Namespace, data_dir: Path) -> int:
    if bool(args.change) != bool(args.change_on) or (args.change and not args.replay):
        raise ConfigurationError(
            "재배치는 --replay와 --change-on, --change를 함께 지정하세요."
        )
    fixed = {
        **fixed_meals(args.fixed_breakfast, "breakfast"),
        **fixed_meals(args.fixed_dinner, "dinner"),
    }
    board = None
    if args.replay:
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        model = replay_weekly_model(args.start)
        household = SAMPLE
        database = "replay.sqlite3"
    else:
        household = read_household(data_dir)
        board = configured_board()
        name = configured_model()
        model = adapt_model(
            name,
            init_chat_model(
                name, timeout=120, max_retries=initial_model_attempts(name)
            ),
        )
        database = "meal-alert.sqlite3"
    store = Store(external_path(data_dir / database))
    mode = "replay" if args.replay else "live"
    kakao = None
    if not args.replay:
        try:
            if parameters := configured_kakao(board):
                sender, board_url = parameters
                kakao = KakaoNotices.for_self(store, board_url, sender)
        except ConfigurationError:
            pass  # The daemon reports optional Kakao misconfiguration on Discord.
    service = MealService(
        store,
        household,
        lambda _event, _alternate: model,
        mode=mode,
        board=board,
        board_members=os.environ.get("NOTION_BOARD_MEMBER_IDS", "").split(","),
        kakao=kakao,
    )
    try:
        result, due_at = service.generate_weekly_event(args.start, fixed, manual=True)
        if due_at is not None:
            sleep(max(0, (due_at - service.retry_clock()).total_seconds()))
            result = service.run_model_retry(
                service.retry_clock(), key=f"{args.start}:week"
            )
        if result is None:
            state = service.model_retries.state(f"{args.start}:week")
            if state in ("initial", "pending", "running", "recovering"):
                print("주간 계획 재시도가 이미 예약됐어요.")
                return 0
            result = service.weekly.pending(args.start) if state == "done" else None
        if result is None:
            raise ConfigurationError(WEEKLY_FAILURE_NOTICE)
        draft_id, plan = result
    except DecisionError as exc:
        raise ConfigurationError(str(exc)) from exc
    if args.replay:
        print("가상 데이터 · Discord 발송 없음")
    print(service.weekly.format_draft(draft_id))
    if args.change:
        pantry = service.household().pantry
        approved = service.weekly.approved_inventory(plan.start)
        before = weekly_pantry(
            pantry, today=args.change_on, confirmed_inventory=approved
        )
        try:
            change = propose_weekly_change(
                plan, args.change, args.change_on, before.available
            )
        except WeeklyChangeError as exc:
            raise ConfigurationError(str(exc)) from exc
        if change is None:
            raise ConfigurationError("지원하는 주간 계획 재배치 문장을 입력하세요.")
        after = weekly_pantry(
            pantry,
            today=args.change_on,
            confirmed_inventory=[*approved, *change.confirmed_inventory],
        )
        previous, _ = before.split_needs(weekly_needs(plan, []))
        current, _ = after.split_needs(weekly_needs(change.plan, []))
        change.trace["shopping_dates"] = shopping_changes(previous, current)
        store.log(f"weekly:{plan.start}", "weekly_change_proposed", **change.trace)
        print("\n가상 재배치와 판단 기록")
        print(json.dumps(change.trace, ensure_ascii=False))
    elif not args.replay:
        print(
            f"Discord에서 ‘주간 계획 승인 {draft_id}’과 ‘주간 장보기 승인 {draft_id}’을 각각 확인할 수 있어요."
        )
    return 0


def check_claude_response(response: Any) -> None:
    if not response.is_success:
        # Provider error bodies can enter the graph's model error spans.
        raise RuntimeError("Claude API 요청에 실패했습니다.")


def run_live_model_export(case: str | None) -> int:
    key = validate_opt_in()
    name = configured_model()
    if not name.startswith("anthropic:"):
        raise ConfigurationError(
            "실제 제출 재생에는 MEAL_MODEL을 anthropic:으로 설정하세요."
        )
    try:
        from anthropic import DefaultHttpxClient
    except ImportError:
        raise ConfigurationError("맥미니의 Claude SDK 설치를 확인하세요.") from None
    cases = (case,) if case else LIVE_MODEL_CASES
    with DefaultHttpxClient(
        timeout=120,
        follow_redirects=False,
        event_hooks={"response": [check_claude_response]},
    ) as transport:
        model = adapt_model(
            name,
            init_chat_model(
                name,
                timeout=120,
                max_retries=0,
                max_tokens=8192,
                base_url="https://api.anthropic.com",
                http_client=transport,
            ),
        )
        links = dict(asyncio.run(export_live_model_traces(model, key, cases)))

    for slug in cases:
        root_name = slug + LIVE_MODEL_SUFFIX
        if public_url := links.get(root_name):
            decision = (
                "주간 계획 승인"
                if slug == LIVE_MODEL_CASES[0]
                else "외식 재배치·알림 보류"
            )
            print(
                f"{slug} 검증 통과 · 14끼니 · 평일 아침 10분 · 늦잠 세트 · 읽기 도구 · {decision}"
            )
            print(f"{root_name} {public_url}")
        else:
            print(f"{slug} 실제 모델 또는 앱 검증 실패 · 공개 링크 없음")
    return int(len(links) != len(cases))


def run_eval_command(args: argparse.Namespace) -> int:
    if os.environ.get("MEAL_DATA_DIR"):
        raise ConfigurationError("운영 데이터 경로가 설정되어 평가를 실행할 수 없어요.")
    if not args.live_model:
        return run_evaluation(args.output_dir, limit=args.limit, jobs=args.jobs)

    name = configured_model()
    if not re.fullmatch(r"anthropic:claude-[a-z0-9.-]+", name):
        raise ConfigurationError(
            "실제 평가에는 MEAL_MODEL에 Claude API 모델을 설정하세요."
        )
    try:
        from anthropic import DefaultHttpxClient
    except ImportError:
        raise ConfigurationError("맥미니의 Claude SDK 설치를 확인하세요.") from None

    with DefaultHttpxClient(timeout=120, follow_redirects=False) as transport:
        model = adapt_model(
            name,
            init_chat_model(
                name,
                timeout=120,
                max_retries=0,
                max_tokens=8192,
                base_url="https://api.anthropic.com",
                http_client=transport,
            ),
        )
        return run_evaluation(
            args.output_dir,
            limit=args.limit,
            jobs=args.jobs,
            live_factory=lambda: model,
            model_name=name,
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="가족 식단 알리미")
    commands = parser.add_subparsers(dest="command", required=True)
    descriptions = {
        "run": "실전 Discord 봇 실행",
        "check": "네트워크 연결 없이 실전 설정 검사",
        "replay": "가상 이벤트를 Discord 발송 없이 재생",
        "history": "로컬 판단 기록(JSONL) 보기",
        "shopping": "승인된 로컬 장보기 목록(JSONL) 보기",
        "trial-draft": "공유용 끼니별 시험 기록 초안 출력",
    }
    for command, description in descriptions.items():
        options = commands.add_parser(command, help=description)
        options.add_argument(
            "--data-dir", type=Path, required=True, help="저장소 바깥의 데이터 디렉터리"
        )
        if command == "replay":
            options.add_argument("--at", type=datetime.fromisoformat, required=True)
            options.add_argument(
                "--scenario",
                choices=(*SCENARIOS, HOUSEHOLD_SCENARIO, *REMINDER_SCENARIOS),
                default="approve",
            )
        if command in ("history", "shopping", "trial-draft"):
            options.add_argument(
                "--replay", action="store_true", help="가상 재생 기록 읽기"
            )
        if command == "trial-draft":
            options.add_argument("--date", required=True, help="먹는 날(YYYY-MM-DD)")
    export = commands.add_parser(
        "export-traces", help=f"제출용 가상 재생 기록 {len(CASES)}개 내보내기"
    )
    export.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="결정적 로컬 재생 기록 폴더",
    )
    export.add_argument(
        "--langsmith",
        action="store_true",
        help="가상 재생 5건을 LangSmith에 보내고 공개 공유 링크 출력",
    )
    export.add_argument(
        "--live-model",
        action="store_true",
        help="가상 가족의 08·10 사례를 실제 Claude로 실행",
    )
    export.add_argument(
        "--live-case", choices=LIVE_MODEL_CASES, help="실제 Claude로 한 사례만 실행"
    )
    evaluate = commands.add_parser("eval", help="가상 가족으로 판단 정확성 평가")
    evaluate.add_argument("--live-model", action="store_true", help="실제 Claude 사용")
    evaluate.add_argument("--limit", type=int, choices=(30, 50), default=50)
    evaluate.add_argument("--jobs", type=int, choices=(1, 2, 3, 4), default=2)
    evaluate.add_argument("--output-dir", type=Path, default=DEFAULT_EVAL_OUTPUT)
    weekly = commands.add_parser(
        "weekly-plan", help="7일치 아침·저녁 계획 초안을 바로 생성"
    )
    weekly.add_argument("--start", type=date.fromisoformat, required=True)
    weekly.add_argument("--data-dir", type=Path, required=True)
    weekly.add_argument(
        "--fixed-dinner", action="append", default=[], metavar="DATE=MENU"
    )
    weekly.add_argument(
        "--fixed-breakfast", action="append", default=[], metavar="DATE=MENU"
    )
    weekly.add_argument(
        "--replay", action="store_true", help="키 없이 가상 입력으로 재생"
    )
    weekly.add_argument("--change", help="가상 재배치 요청")
    weekly.add_argument(
        "--change-on", type=date.fromisoformat, help="가상 재배치 요청일"
    )
    resend = commands.add_parser(
        "weekly-resend", help="기존 주간 계획을 새 형식으로 한 번 발송 대기열에 등록"
    )
    resend.add_argument("--data-dir", type=Path, required=True)
    resend.add_argument("--draft-id", type=int, help="다시 보낼 기존 계획 번호")
    resend.add_argument(
        "--replay", action="store_true", help="재생 데이터베이스에만 등록"
    )
    board = commands.add_parser(
        "board-replay", help="가상 노션 보드 동기화와 판단 재생"
    )
    board.add_argument("--data-dir", type=Path, required=True)
    kakao = commands.add_parser(
        "kakao-replay", help="가상 카카오 발송과 Discord 실패 알림 재생"
    )
    kakao.add_argument("--data-dir", type=Path, required=True)
    failures = kakao.add_mutually_exclusive_group()
    failures.add_argument("--failure", choices=("send", "refresh"))
    failures.add_argument("--card-scenario", choices=CARD_SCENARIOS)
    login = commands.add_parser(
        "kakao-login", help="카카오 로그인 후 본인 메시지 토큰을 비공개 .env에 저장"
    )
    login.add_argument(
        "--test-send",
        action="store_true",
        help="저장 뒤 본인 카카오톡으로 시험 메시지 한 통",
    )
    retry = commands.add_parser(
        "model-failure-replay", help="모델 호출 실패와 90초 후 재시도를 가상으로 재생"
    )
    retry.add_argument("--data-dir", type=Path, required=True)
    retry.add_argument("--scope", choices=("meal", "week"), required=True)
    retry.add_argument(
        "--scenario", choices=("recovered", "failed", "kakao-failed"), required=True
    )
    return parser.parse_args()


def main() -> int:
    # Keep environment-enabled tracing out of every implicit CLI path.
    with tracing_context(enabled=False):
        return run_command(parse_args())


def run_command(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    configure_private_permissions()
    try:
        if args.command == "eval":
            return run_eval_command(args)
        if args.command == "export-traces":
            if args.live_model:
                if not args.langsmith:
                    raise ConfigurationError(
                        "--live-model에는 --langsmith가 필요합니다."
                    )
                return run_live_model_export(args.live_case)
            if args.live_case is not None:
                raise ConfigurationError("--live-case에는 --live-model이 필요합니다.")
            links = asyncio.run(
                export_traces(args.output_dir, langsmith=args.langsmith)
            )
            print(
                f"제출용 가상 재생 기록 {len(CASES)}개를 Markdown과 JSON으로 내보냈습니다."
            )
            for case, public_url in links:
                print(f"{case} {public_url}")
            return 0
        if args.command == "kakao-login":
            return run_kakao_login(args.test_send)
        data_dir = external_path(args.data_dir)
        if args.command == "weekly-plan":
            return run_weekly_plan(args, data_dir)
        if args.command == "weekly-resend":
            database = "replay.sqlite3" if args.replay else "meal-alert.sqlite3"
            path = external_path(data_dir / database)
            if not path.is_file():
                raise ConfigurationError("재전송에 사용할 데이터베이스가 없습니다.")
            result = WeeklyStore(Store(path)).queue_format_resend(
                datetime.now(KST).date(), args.draft_id
            )
            if result is None:
                raise ConfigurationError(
                    "다시 보낼 주간 초안이나 이번 주 승인 계획이 없습니다."
                )
            draft_id, queued = result
            print(
                f"주간 계획 {draft_id}의 새 형식 재전송을 {'대기열에 등록했어요' if queued else '이미 등록했어요'}."
            )
            return 0
        if args.command == "board-replay":
            data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            return run_board_replay(
                Store(external_path(data_dir / "replay.sqlite3")), SAMPLE
            )
        if args.command == "model-failure-replay":
            data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            return run_model_failure_replay(
                Store(external_path(data_dir / "replay.sqlite3")),
                SAMPLE,
                args.scope,
                args.scenario,
            )
        if args.command == "kakao-replay":
            data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            return run_kakao_replay(
                Store(external_path(data_dir / "replay.sqlite3")),
                SAMPLE,
                args.failure,
                card_scenario=args.card_scenario,
            )
        if args.command == "replay":
            data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            return asyncio.run(replay(args.at, args.scenario, data_dir))
        if args.command in ("history", "shopping", "trial-draft"):
            database = "replay.sqlite3" if args.replay else "meal-alert.sqlite3"
            path = external_path(data_dir / database)
            if args.command == "trial-draft":
                try:
                    meal_date = date.fromisoformat(args.date)
                    if meal_date.isoformat() != args.date:
                        raise ValueError
                except ValueError:
                    print("날짜를 YYYY-MM-DD 형식으로 입력하세요.")
                    return 1
                try:
                    print(trial_draft(path, meal_date))
                except (OSError, sqlite3.Error, TypeError, ValueError):
                    print("판단 기록을 읽지 못했습니다.")
                    return 1
                return 0
            if not path.is_file():
                raise ConfigurationError("아직 해당 실행의 데이터베이스가 없습니다.")
            store = Store(path)
            print_json(store.audit() if args.command == "history" else store.shopping())
            return 0
        household = read_household(data_dir)
        token, channel_id, owner_id, model_name = config()
        board = configured_board()
        kakao_config = None
        kakao_warning = None
        try:
            kakao_config = configured_kakao(board, check=args.command == "check")
        except ConfigurationError as exc:
            if args.command == "check":
                raise
            kakao_warning = str(exc)
        if args.command == "check":
            print(
                "로컬 입력과 필수 환경변수를 확인했습니다. Discord·모델 연결은 확인하지 않았습니다."
            )
            return 0
        model = adapt_model(
            model_name,
            init_chat_model(
                model_name,
                timeout=120,
                max_retries=initial_model_attempts(model_name),
            ),
        )
        store = Store(external_path(data_dir / "meal-alert.sqlite3"))
        kakao = None
        if kakao_config:
            sender, board_url = kakao_config
            kakao = KakaoNotices.for_self(store, board_url, sender)
        service = MealService(
            store,
            household,
            lambda _event, _alternate: model,
            mode="live",
            weekly_mode=True,
            board=board,
            board_members=os.environ.get("NOTION_BOARD_MEMBER_IDS", "").split(","),
            kakao=kakao,
        )
        bot = MealBot(service, channel_id, owner_id)
        bot.kakao_warning = kakao_warning
        bot.run(token, log_handler=None)
        return 0
    except (ExportError, LangSmithReplayError) as exc:
        print(f"내보내기 실패: {exc}")
        return 1
    except discord.PrivilegedIntentsRequired:
        print(
            "Discord Developer Portal의 Bot → Message Content Intent를 켠 뒤 다시 실행하세요."
        )
        return 1
    except (ConfigurationError, ValueError, discord.LoginFailure) as exc:
        if isinstance(exc, ConfigurationError):
            print(f"설정 확인: {exc}")
        elif isinstance(exc, discord.LoginFailure):
            print(
                "Discord 봇 인증에 실패했습니다. 실행 호스트의 토큰 설정을 확인하세요."
            )
        else:
            print("시간 형식 또는 설정을 확인하세요.")
        return 1
    except Exception as exc:  # noqa: BLE001 — do not print authentication or family data in provider exceptions.
        print(f"실행을 마치지 못했습니다 ({type(exc).__name__}).")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
