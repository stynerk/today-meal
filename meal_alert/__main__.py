import argparse
import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import discord
from langchain.chat_models import init_chat_model

from .decision import replay_model
from .delivery import dispatch_pending
from .discord_bot import MealBot, button_choices
from .domain import Household, MealEvent
from .replay_correction import DURABLE_REPLY, TEMPORARY_REPLY, CorrectionReplayModel
from .service import MealService
from .state import Store

SAMPLE = Path(__file__).resolve().parent.parent / "examples" / "household.json"
CORRECTION_SAMPLE = SAMPLE.with_name("correction_household.json")
CORRECTION_SCENARIOS = ("correction-remember", "correction-once", "correction-one-off")
SCENARIOS = (
    "approve",
    "decline",
    "skip",
    "alternate",
    "no-shopping",
    *CORRECTION_SCENARIOS,
)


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
    model = os.environ["MEAL_MODEL"].strip()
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
    return (
        os.environ["DISCORD_BOT_TOKEN"],
        parse_id("DISCORD_CHANNEL_ID"),
        parse_id("DISCORD_OWNER_ID"),
        model,
    )


def configure_private_permissions() -> None:
    os.umask(0o077)


def read_household(data_dir: Path) -> Path:
    path = external_path(data_dir / "household.json")
    try:
        Household.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigurationError(
            "데이터 디렉터리의 household.json을 읽거나 검증하지 못했습니다."
        ) from exc
    return path


def print_json(lines: list[dict[str, Any]]) -> None:
    for line in lines:
        print(json.dumps(line, ensure_ascii=False))


async def replay(
    when: datetime,
    scenario: str,
    data_dir: Path,
) -> int:
    event = MealEvent.matching(when)
    if event is None:
        raise ConfigurationError("재생 시각은 한국 시간 17:00 또는 22:00이어야 합니다.")
    path = external_path(data_dir / "replay.sqlite3")
    store = Store(path)
    correcting = scenario in CORRECTION_SCENARIOS

    def model_factory(current: MealEvent, alternate: bool):
        if correcting:
            return CorrectionReplayModel(follow_up=current.key != event.key)
        return replay_model(current, alternate, scenario != "no-shopping")

    service = MealService(
        store,
        CORRECTION_SAMPLE if correcting else SAMPLE,
        model_factory,
        mode="replay",
    )
    sent: list[tuple[int, int, str]] = []
    print("이벤트 재생 · 가상 데이터 · Discord 발송 없음")

    async def simulated_discord(message: dict[str, Any], content: str) -> int:
        message_id = 1000 + message["id"]
        kind = message["kind"]
        print(content)
        labels = button_choices(kind, bool(message["payload"].get("preference")))
        print(" / ".join(label for _, label in labels))
        sent.append((message["proposal_id"], message_id, kind))
        return message_id

    if not await asyncio.to_thread(service.scheduled, event):
        print(
            "이벤트를 보류했습니다. 같은 재생 DB의 중복 시각이거나 모델 판단이 보류됐습니다."
        )
        return 1
    await dispatch_pending(store, simulated_discord)
    proposal_id, message_id, _ = sent[0]
    trace_keys = {event.key}
    if correcting:
        reply = TEMPORARY_REPLY if scenario == "correction-one-off" else DURABLE_REPLY
        print("가상 글 답장:", reply)
        if not await asyncio.to_thread(
            service.text_reply, message_id, 9000 + message_id, reply
        ):
            return 1
        await dispatch_pending(store, simulated_discord)
        proposal_id, message_id, _ = sent[-1]
        if scenario != "correction-one-off":
            action = "remember" if scenario == "correction-remember" else "once"
            if not service.action(action, proposal_id, message_id):
                return 1
            print("취향 선택:", "기억하기" if action == "remember" else "이번만")
        when_next = event.scheduled_at.replace(hour=22)
        if event.meal == "breakfast":
            when_next = (event.scheduled_at + timedelta(days=1)).replace(hour=17)
        next_event = MealEvent.matching(when_next)
        if next_event is None or not await asyncio.to_thread(
            service.scheduled, next_event
        ):
            return 1
        trace_keys.add(next_event.key)
    elif scenario == "skip":
        service.action("skip", proposal_id, message_id)
    elif scenario == "alternate":
        await asyncio.to_thread(service.action, "alternate", proposal_id, message_id)
    else:
        service.action("accept", proposal_id, message_id)
    await dispatch_pending(store, simulated_discord)
    if scenario in ("approve", "decline") and sent[-1][2] == "shopping":
        proposal_id, message_id, _ = sent[-1]
        service.action(
            "approve" if scenario == "approve" else "decline", proposal_id, message_id
        )
    print("장보기 목록 항목:", len(store.shopping()))
    print(
        "기록:",
        ", ".join(
            row["action"] for row in store.audit() if row["event_key"] in trace_keys
        ),
    )
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="가족 식단 알리미")
    commands = parser.add_subparsers(dest="command", required=True)
    descriptions = {
        "run": "실전 Discord 봇 실행",
        "check": "네트워크 연결 없이 실전 설정 검사",
        "replay": "가상 이벤트를 Discord 발송 없이 재생",
        "history": "로컬 판단 기록(JSONL) 보기",
        "shopping": "승인된 로컬 장보기 목록(JSONL) 보기",
    }
    for command, description in descriptions.items():
        options = commands.add_parser(command, help=description)
        options.add_argument(
            "--data-dir", type=Path, required=True, help="저장소 바깥의 데이터 디렉터리"
        )
        if command == "replay":
            options.add_argument("--at", type=datetime.fromisoformat, required=True)
            options.add_argument("--scenario", choices=SCENARIOS, default="approve")
        if command in ("history", "shopping"):
            options.add_argument(
                "--replay", action="store_true", help="가상 재생 기록 읽기"
            )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    configure_private_permissions()
    try:
        data_dir = external_path(args.data_dir)
        if args.command == "replay":
            data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            return asyncio.run(replay(args.at, args.scenario, data_dir))
        if args.command in ("history", "shopping"):
            database = "replay.sqlite3" if args.replay else "meal-alert.sqlite3"
            path = external_path(data_dir / database)
            if not path.is_file():
                raise ConfigurationError("아직 해당 실행의 데이터베이스가 없습니다.")
            store = Store(path)
            print_json(store.audit() if args.command == "history" else store.shopping())
            return 0
        household = read_household(data_dir)
        token, channel_id, owner_id, model_name = config()
        if args.command == "check":
            print(
                "로컬 입력과 필수 환경변수를 확인했습니다. Discord·모델 연결은 확인하지 않았습니다."
            )
            return 0
        model = init_chat_model(model_name, timeout=25, max_retries=1)
        store = Store(external_path(data_dir / "meal-alert.sqlite3"))
        service = MealService(
            store, household, lambda _event, _alternate: model, mode="live"
        )
        MealBot(service, channel_id, owner_id).run(token, log_handler=None)
        return 0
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
