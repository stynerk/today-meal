"""실제 모델의 주간 계획 판단을 가상 가족 50건으로 채점한다.

저장소 루트에서 실행한다. 운영 데이터는 읽지 않고 LangSmith로도 보내지 않는다.
  .venv/bin/python -m eval.run --mock             # 키 없이 채점 코드만 확인
  .venv/bin/python -m eval.run --limit 1          # 실제 모델 1건
  .venv/bin/python -m eval.run                    # 남은 건 이어서 실행
"""

import argparse
import json
import os
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from pathlib import Path
from typing import Any

from langchain_core.callbacks import get_usage_metadata_callback

from meal_alert.decision import DecisionError
from meal_alert.domain import normalized
from meal_alert.model_failures import ModelCallError
from meal_alert.model_setup import adapt_model
from meal_alert.weekly_plan import (
    WeeklyPlan,
    generate_weekly_plan,
    replay_weekly_model,
)

HERE = Path(__file__).parent
ATTEMPTS = 3
# 같은 재료를 다르게 부르는 말. 승인한 재료를 썼는지 볼 때만 쓴다.
SAME_FOOD = {
    "소고기": ("쇠고기", "국거리"),
    "닭고기": ("닭",),
    "돼지고기": ("돼지",),
    "달걀": ("계란",),
}


def uses(name: str, foods: set[str]) -> bool:
    if len(name) == 1:  # '무'가 '나무'에 걸리지 않게 한다.
        return any(food.startswith(name) for food in foods)
    return any(
        normalized(word) in food
        for word in (name, *SAME_FOOD.get(name, ()))
        for food in foods
    )


def score(plan: WeeklyPlan, case: dict[str, Any]) -> list[str]:
    """기대 조건을 어긴 이유를 돌려준다. 빈 목록이면 통과다."""
    expect, problems = case["expect"], []
    used: set[str] = set()
    for row in plan.meals:
        if row.proposal is None:
            continue
        menu, foods = row.proposal.menu, [*row.proposal.ingredients, *row.backup]
        used.update(normalized(food) for food in row.proposal.ingredients)
        for name in expect.get("absent_menus", []):
            if normalized(name) in normalized(menu):
                problems.append(f"{row.key} 메뉴 '{menu}'에 '{name}'")
        for text in [menu, *foods]:
            cleaned = normalized(text)
            for allowed in expect.get("allowed_foods", []):
                cleaned = cleaned.replace(normalized(allowed), "")
            for name in expect.get("absent_foods", []):
                if normalized(name) in cleaned:
                    problems.append(f"{row.key} '{text}'에 '{name}'")
    for name in expect.get("use_all", []):
        if not uses(name, used):
            problems.append(f"쓰지 않은 승인 재료: {name}")
    return problems


def run_case(case: dict[str, Any], start: date, make_model: Any) -> dict[str, Any]:
    result: dict[str, Any] = {key: case[key] for key in ("id", "area", "given")}
    began = time.monotonic()
    for attempt in range(1, ATTEMPTS + 1):
        result["attempts"] = attempt
        with get_usage_metadata_callback() as usage:
            try:
                plan = generate_weekly_plan(
                    make_model(),
                    start,
                    {},
                    [],
                    case["approved"],
                    case["preferences"],
                    lambda _: None,
                )
            except ModelCallError as error:
                # 통신·한도 오류는 판단이 아니므로 다시 시도하고, 끝까지 실패하면 따로 센다.
                result.update(status="call_failed", problems=[error.kind])
                if error.kind in ("auth", "request") or attempt == ATTEMPTS:
                    break
                time.sleep(20 * attempt)
                continue
            except DecisionError as error:
                result.update(status="fail", problems=[f"앱 검증: {error}"])
            except Exception as error:  # noqa: BLE001 - 오류 본문은 남기지 않는다.
                result.update(status="fail", problems=[f"오류: {type(error).__name__}"])
            else:
                problems = score(plan, case)
                result.update(
                    status="fail" if problems else "pass",
                    problems=problems,
                    menus={row.key: row.menu for row in plan.meals},
                )
        totals = list(usage.usage_metadata.values())
        result["input_tokens"] = sum(item["input_tokens"] for item in totals)
        result["output_tokens"] = sum(item["output_tokens"] for item in totals)
        break
    result["seconds"] = round(time.monotonic() - began, 1)
    return result


def summary(results: list[dict[str, Any]], meta: dict[str, str]) -> str:
    count = Counter((row["area"], row["status"]) for row in results)
    judged = [row for row in results if row["status"] != "call_failed"]
    passed = sum(row["status"] == "pass" for row in judged)
    lines = [
        "# 실제 모델 평가 결과",
        "",
        f"- 모델: {meta['model']} · 커밋: {meta['commit']} · 실행일: {meta['date']}",
        f"- 통과 {passed} / 판단 {len(judged)} (호출 실패 {len(results) - len(judged)}건은 따로 셈)",
        "- 가상 가족 데이터, 건당 1회 실행. 기대 조건은 자체 작성",
        "",
        "| 영역 | 건수 | 통과 | 실패 | 호출 실패 |",
        "|---|---|---|---|---|",
    ]
    for area in dict.fromkeys(row["area"] for row in results):
        cells = [count[area, status] for status in ("pass", "fail", "call_failed")]
        lines.append(
            f"| {area} | {sum(cells)} | {cells[0]} | {cells[1]} | {cells[2]} |"
        )
    lines += ["", "## 통과하지 못한 건", ""]
    lines += [
        f"- {row['id']} {row['area']} ({row['given']}): {'; '.join(row['problems'][:4])}"
        for row in results
        if row["status"] != "pass"
    ] or ["- 없음"]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mock", action="store_true", help="모의 모델로 채점 코드 확인"
    )
    parser.add_argument("--limit", type=int, help="이번에 실행할 최대 건수")
    parser.add_argument("--workers", type=int, default=3, help="동시 실행 수")
    args = parser.parse_args()
    if os.environ.get("MEAL_DATA_DIR"):
        sys.exit("운영 데이터 설정(MEAL_DATA_DIR)을 해제한 뒤 실행하세요.")

    data = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
    start = date.fromisoformat(data["start"])
    name = "mock" if args.mock else os.environ.get("MEAL_MODEL", "").strip()
    if args.mock:

        def make_model() -> Any:
            return replay_weekly_model(start)
    else:
        if not name.startswith("anthropic:") or not os.environ.get("ANTHROPIC_API_KEY"):
            sys.exit("MEAL_MODEL(anthropic:...)과 ANTHROPIC_API_KEY가 필요합니다.")
        from langchain.chat_models import init_chat_model

        def make_model() -> Any:
            return adapt_model(
                name,
                init_chat_model(name, timeout=120, max_retries=0, max_tokens=8192),
            )

    commit = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        cwd=HERE,
        check=False,
    ).stdout.strip()
    meta = {
        "model": name,
        "commit": commit,
        "date": datetime.now().astimezone().date().isoformat(),
    }
    path = HERE / ("results-mock.json" if args.mock else "results.json")
    done: dict[str, Any] = {}
    if path.exists() and not args.mock:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved["meta"]["model"] != name:
            sys.exit("다른 모델의 results.json이 있습니다. 옮긴 뒤 실행하세요.")
        # 판단이 끝난 건은 결과가 나빠도 다시 돌리지 않는다.
        done = {
            row["id"]: row for row in saved["results"] if row["status"] != "call_failed"
        }
    todo = [case for case in data["cases"] if case["id"] not in done][: args.limit]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        jobs = [pool.submit(run_case, case, start, make_model) for case in todo]
        for job in as_completed(jobs):
            row = job.result()
            done[row["id"]] = row
            print(
                f"{row['id']} {row['area']} {row['status']} {row['seconds']}초 "
                + "; ".join(row["problems"][:2]),
                flush=True,
            )
            results = [done[key] for key in sorted(done)]
            path.write_text(
                json.dumps(
                    {"meta": meta, "results": results}, ensure_ascii=False, indent=1
                )
                + "\n",
                encoding="utf-8",
            )
    report = summary([done[key] for key in sorted(done)], meta)
    path.with_suffix(".md").write_text(report, encoding="utf-8")
    print("\n" + report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
