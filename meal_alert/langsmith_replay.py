"""Share selected, freshly generated submission replays with LangSmith."""

import os
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from langsmith import Client, traceable, tracing_context
from langsmith.run_trees import RunTree
from requests import Response, Session

SUBMISSION_CASES = frozenset(
    {
        "03-shopping-declined",
        "08-weekly-approved",
        "09-assigned-silence",
        "10-away-rescheduled",
        "13-weekly-button-edit",
    }
)
_SYNTHETIC_REPLAY = ContextVar("langsmith_synthetic_replay", default=False)
API_URL = "https://api.smith.langchain.com"
WEB_URL = "https://smith.langchain.com"


class LangSmithReplayError(Exception):
    """The submission replay could not be uploaded or shared."""


class _ReplaySession(Session):
    """Track trace transport failures before the SDK can swallow them."""

    failed = False

    def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> Response:
        try:
            target = urlsplit(url)
            if (
                self.failed
                or target.scheme != "https"
                or target.netloc != urlsplit(API_URL).netloc
            ):
                raise ValueError
            kwargs["allow_redirects"] = False
            response = super().request(method, url, *args, **kwargs)
            if not 200 <= response.status_code < 300:
                response.close()
                raise ValueError
            return response
        except Exception:  # noqa: BLE001 — sanitize third-party bodies before SDK logging.
            self.failed = True
            raise LangSmithReplayError("LangSmith trace 요청에 실패했습니다.") from None


def validate_opt_in() -> str:
    if os.environ.get("MEAL_DATA_DIR"):
        raise LangSmithReplayError(
            "운영 데이터 설정이 있는 상태에서는 LangSmith 전송을 사용할 수 없습니다."
        )
    if not (key := os.environ.get("LANGSMITH_API_KEY", "").strip()):
        raise LangSmithReplayError("LangSmith 공유에는 LANGSMITH_API_KEY가 필요합니다.")
    return key


def agent_tracing() -> AbstractContextManager[None]:
    # An ambient LangSmith option cannot opt any agent invocation into export.
    if _SYNTHETIC_REPLAY.get():
        return nullcontext()
    return tracing_context(enabled=False, parent=False)


def _final_decision(report: dict[str, Any]) -> dict[str, Any]:
    evidence = report.get("evidence", {})
    return {
        "summary": report["summary"],
        "events": [
            row["details"]["input"]
            for row in report["trace"]
            if row["action"] == "event_received"
        ],
        "reply_or_board_input": evidence.get("input"),
        "result": {key: value for key, value in evidence.items() if key != "input"},
        "decisions": [
            {"action": row["action"], **row["details"]}
            for row in report["trace"]
            if row["action"] in ("held", "shopping_declined")
        ],
    }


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


async def share_submission_replays(
    names: tuple[str, ...],
    key: str,
    replay: Callable[[str], Awaitable[dict[str, Any]]],
) -> list[tuple[str, str]]:
    if len(names) != len(SUBMISSION_CASES) or set(names) != SUBMISSION_CASES:
        raise LangSmithReplayError("공유할 가상 재생 5건을 확인하지 못했습니다.")

    project = os.environ.get("LANGSMITH_PROJECT", "").strip() or "default"
    completed: list[tuple[str, UUID]] = []

    def remember_root(run: RunTree) -> None:
        completed.append((run.name, run.id))

    @traceable(
        run_type="chain",
        process_inputs=lambda inputs: {
            "case": inputs["case"],
            "source": "synthetic-replay",
        },
        process_outputs=_final_decision,
    )
    async def run_case(case: str) -> dict[str, Any]:
        return await replay(case)

    session = _ReplaySession()
    try:
        client = Client(
            api_urls={API_URL: key},
            web_url=WEB_URL,
            session=session,
            auto_batch_tracing=False,
            omit_traced_runtime_info=True,
            tracing_mode="langsmith",
            tracing_sampling_rate=1.0,
        )
        try:
            for case in names:
                capability = _SYNTHETIC_REPLAY.set(True)
                try:
                    with tracing_context(
                        enabled=True,
                        project_name=project,
                        client=client,
                        parent=False,
                        replicas=[],
                    ):
                        await run_case(
                            case,
                            langsmith_extra={"name": case, "on_end": remember_root},
                        )
                finally:
                    _SYNTHETIC_REPLAY.reset(capability)
                if session.failed:
                    raise LangSmithReplayError("LangSmith trace 요청에 실패했습니다.")
            if [name for name, _ in completed] != list(names):
                raise ValueError("Missing replay trace roots")
            return [
                (name, _public_url(client.share_run(run_id)))
                for name, run_id in completed
            ]
        finally:
            client.close()
    except Exception:  # noqa: BLE001 — normalize provider and SDK failures at the boundary.
        raise LangSmithReplayError(
            "LangSmith 공유를 완료하지 못했습니다. 생성한 로컬 기록을 사용할 수 있습니다."
        ) from None
    finally:
        session.close()
