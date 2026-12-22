"""Run predefined meal evaluations and write privacy-safe evidence after each case."""

import json
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic
from typing import Any

from langsmith import tracing_context

from .decision import DecisionError
from .domain import KST
from .eval_scenarios import CHECKS, Case, ModelFactory, exercise
from .model_failures import ModelCallError
from .service import ProposalUnavailable

DEFAULT_EVAL_OUTPUT = Path(__file__).resolve().parent.parent / "docs/reference/eval"
FIXTURE_PATH = Path(__file__).with_name("eval_cases.json")
SCENARIO_MINIMUM = {
    "weekly": 10,
    "feedback": 5,
    "alternate": 5,
    "silence": 5,
    "correction": 5,
}
MODEL_CASES = {"weekly", "feedback", "alternate"}


def load_cases() -> list[Case]:
    cases = [
        Case(**item) for item in json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    ]
    if (
        len(cases) != 50
        or len({case.id for case in cases}) != len(cases)
        or any(
            case.kind not in CHECKS or not re.fullmatch(r"[a-z]+-\d{2}", case.id)
            for case in cases
        )
        or Counter(case.kind for case in cases[:30]) != SCENARIO_MINIMUM
    ):
        raise ValueError("가상 평가 사례의 식별자 또는 30건 유형별 구성이 잘못됐어요.")
    return cases


def _case_result(case: Case, live_factory: ModelFactory | None) -> dict[str, Any]:
    attempts = 0

    def counted_factory():
        nonlocal attempts
        attempts += 1
        assert live_factory is not None
        return live_factory()

    start = monotonic()
    checks = {}
    try:
        with (
            TemporaryDirectory(prefix="meal-eval-case-") as root,
            tracing_context(enabled=False, parent=False),
        ):
            checks, _ = exercise(
                case, Path(root), counted_factory if live_factory else None
            )
        failures = [label for label, ok in checks.items() if not ok]
    except ModelCallError as error:
        failures = [f"모델 요청 실패 ({error.kind})"]
    except (DecisionError, ProposalUnavailable):
        failures = ["앱의 모델 응답 검증을 통과하지 못했어요."]
    except Exception as error:  # noqa: BLE001 — provider errors and input values are not public.
        failures = [f"사례 처리 실패 ({type(error).__name__})"]
    return {
        "id": case.id,
        "kind": case.kind,
        "input": case.input,
        "expected": case.expected,
        "checks": checks,
        "passed": bool(checks) and not failures,
        "failures": failures or ([] if checks else ["검사 결과가 없어요."]),
        "model_attempts": attempts,
        "seconds": round(monotonic() - start, 2),
    }


def _replace_file(path: Path, content: str) -> None:
    with NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(content)
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _write_summary(output: Path, report: dict[str, Any]) -> None:
    stem = report["mode"]
    rows = report["results"]
    if stem == "live":
        headline = f"실제 Claude 평가 · {report['passed']}/{report['finished']} 통과"
        explanation = (
            f"모델 사용 사례 {report['model_finished']}건 중 {report['model_passed']}건 통과. "
            f"규칙 처리 사례 {report['rule_finished']}건 중 {report['rule_passed']}건 통과."
        )
    else:
        headline = "모의 평가 · 실행 구조 확인"
        explanation = "이 결과는 실제 모델 통과율의 근거로 쓰지 않습니다."
    lines = [
        f"# {headline}",
        "",
        f"- 선택 {report['selected']}건 · 완료 {report['finished']}건 · 실패 {report['failed']}건",
        f"- {explanation}",
        f"- 경과 {report['duration_seconds']}초",
        "",
        "| 사례 | 유형 | 결과 | 실패 이유 |",
        "| --- | --- | --- | --- |",
        *[
            f"| {row['id']} | {CHECKS[row['kind']]} | {'통과' if row['passed'] else '실패'} | "
            f"{', '.join(row['failures']) or '—'} |"
            for row in rows
        ],
        "",
        "가상 가족 입력, 사전 기대 판단, 검사별 결과는 같은 이름의 JSON에서 확인할 수 있습니다.",
        "",
    ]
    _replace_file(
        output / f"{stem}.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    )
    _replace_file(output / f"{stem}.md", "\n".join(lines))


def run_evaluation(
    output: Path,
    *,
    limit: int = 50,
    jobs: int = 2,
    live_factory: ModelFactory | None = None,
    model_name: str | None = None,
) -> int:
    if os.environ.get("MEAL_DATA_DIR"):
        raise ValueError("운영 데이터 경로가 설정되어 평가를 실행할 수 없어요.")
    cases = load_cases()[:limit]
    mode = "live" if live_factory is not None else "mock"
    output.mkdir(parents=True, exist_ok=True)
    started_at = datetime.now(KST).isoformat(timespec="seconds")
    start = monotonic()
    results: dict[str, dict[str, Any]] = {}

    def checkpoint() -> None:
        rows = [results[case.id] for case in cases if case.id in results]
        model_rows = [row for row in rows if row["kind"] in MODEL_CASES]
        rule_rows = [row for row in rows if row["kind"] not in MODEL_CASES]
        passed = sum(row["passed"] for row in rows)
        _write_summary(
            output,
            {
                "source": "synthetic-fixtures",
                "mode": mode,
                "model": model_name if mode == "live" else None,
                "started_at": started_at,
                "duration_seconds": round(monotonic() - start, 2),
                "selected": len(cases),
                "selected_ids": [case.id for case in cases],
                "finished": len(rows),
                "passed": passed,
                "failed": len(rows) - passed,
                "model_finished": len(model_rows),
                "model_passed": sum(row["passed"] for row in model_rows),
                "rule_finished": len(rule_rows),
                "rule_passed": sum(row["passed"] for row in rule_rows),
                "results": rows,
            },
        )

    checkpoint()
    with ThreadPoolExecutor(max_workers=jobs) as executor:
        for batch in (cases[:30], cases[30:]):
            in_progress = [
                executor.submit(_case_result, case, live_factory) for case in batch
            ]
            for pending in as_completed(in_progress):
                result = pending.result()
                results[result["id"]] = result
                checkpoint()
                verdict = (
                    "통과"
                    if result["passed"]
                    else f"실패 · {', '.join(result['failures'])}"
                )
                print(
                    f"[{len(results)}/{len(cases)}] {result['id']} {verdict}",
                    flush=True,
                )
    return int(any(not row["passed"] for row in results.values()))
