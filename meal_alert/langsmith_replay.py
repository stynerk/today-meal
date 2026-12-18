"""Share selected, freshly generated submission replays with LangSmith."""

import os
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from langsmith import Client
from langsmith.run_trees import RunTree

SUBMISSION_CASES = frozenset(
    {
        "03-shopping-declined",
        "08-weekly-approved",
        "09-assigned-silence",
        "10-away-rescheduled",
        "13-weekly-button-edit",
    }
)
READ_TOOLS = ("read_household", "read_week_context")
API_URL = "https://api.smith.langchain.com"
WEB_URL = "https://smith.langchain.com"


class LangSmithReplayError(Exception):
    """The submission replay could not be uploaded or shared."""


def validate_opt_in() -> str:
    if os.environ.get("MEAL_DATA_DIR"):
        raise LangSmithReplayError(
            "운영 데이터 설정이 있는 상태에서는 LangSmith 전송을 사용할 수 없습니다."
        )
    if not (key := os.environ.get("LANGSMITH_API_KEY", "").strip()):
        raise LangSmithReplayError("LangSmith 공유에는 LANGSMITH_API_KEY가 필요합니다.")
    return key


def _run_for(report: dict[str, Any], project: str, client: Client) -> RunTree:
    trace = report["trace"]
    evidence = report.get("evidence", {})
    events = [
        row["details"]["input"] for row in trace if row["action"] == "event_received"
    ]
    inputs = {
        "source": report["source"],
        "events": events,
    }
    if "input" in evidence:
        inputs["reply_or_board_input"] = evidence["input"]
    outputs = {
        "summary": report["summary"],
        "result": {key: value for key, value in evidence.items() if key != "input"},
        "decisions": [
            {"action": row["action"], **row["details"]}
            for row in trace
            if row["action"] in ("held", "shopping_declined")
        ],
    }
    run = RunTree(
        name=report["case"],
        run_type="chain",
        inputs=inputs,
        start_time=datetime.now(UTC),
        project_name=project,
        ls_client=client,
        replicas=[],
    )
    for row in trace:
        details = row["details"]
        if row["action"] == "tool_called" and details.get("tool") in READ_TOOLS:
            child = run.create_child(
                name=details["tool"],
                run_type="tool",
                inputs={"event_key": row["event_key"]},
            )
            child.end(outputs={"result": details["result"]})
    run.end(outputs=outputs)
    return run


def _public_url(link: str) -> str:
    parts = urlsplit(link)
    segments = parts.path.split("/")
    if (
        parts.scheme != "https"
        or parts.netloc != "smith.langchain.com"
        or parts.query
        or parts.fragment
        or len(segments) != 4
        or segments[1] != "public"
        or segments[3] != "r"
        or str(UUID(segments[2])) != segments[2]
    ):
        raise ValueError("Invalid share link")
    return link


def share_submission_replays(
    reports: list[dict[str, Any]], key: str
) -> list[tuple[str, str]]:
    # Input comes only from the verified fixtures replayed by export_traces.
    selected = [report for report in reports if report["case"] in SUBMISSION_CASES]
    if (
        {report["case"] for report in selected} != SUBMISSION_CASES
        or len(selected) != len(SUBMISSION_CASES)
        or any(report["source"] != "synthetic-replay" for report in selected)
    ):
        raise LangSmithReplayError("공유할 가상 재생 5건을 확인하지 못했습니다.")

    project = os.environ.get("LANGSMITH_PROJECT", "").strip() or "default"
    try:
        client = Client(
            api_urls={API_URL: key},
            web_url=WEB_URL,
            auto_batch_tracing=False,
            omit_traced_runtime_info=True,
            tracing_mode="langsmith",
            tracing_sampling_rate=1.0,
        )
        try:
            runs = [_run_for(report, project, client) for report in selected]
            for run in runs:
                run.post(exclude_child_runs=False)
            return [(run.name, _public_url(client.share_run(run.id))) for run in runs]
        finally:
            client.close()
    except Exception:  # noqa: BLE001 — normalize provider and SDK failures at the boundary.
        # Provider response bodies can contain authentication values or URLs.
        raise LangSmithReplayError(
            "LangSmith 공유를 완료하지 못했습니다. 생성한 로컬 기록을 사용할 수 있습니다."
        ) from None
