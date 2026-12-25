"""Share selected, freshly generated submission replays with LangSmith."""

import json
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
LIVE_MODEL_CASES = ("08-weekly-approved", "10-away-rescheduled")
LIVE_MODEL_SUFFIX = " (실제 모델)"
_SYNTHETIC_REPLAY = ContextVar("langsmith_synthetic_replay", default=False)
API_URL = "https://api.smith.langchain.com"
WEB_URL = "https://smith.langchain.com"


class LangSmithReplayError(Exception):
    """The submission replay could not be uploaded or shared."""


class _ReplaySession(Session):
    """Track trace transport failures before the SDK can swallow them."""

    failed = False

    def __init__(self, *, scrub_run_errors: bool = False) -> None:
        super().__init__()
        self._scrub_run_errors = scrub_run_errors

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
            if (
                self._scrub_run_errors
                and method.upper() in ("POST", "PATCH")
                and (target.path == "/runs" or target.path.startswith("/runs/"))
            ):
                body = json.loads(kwargs["data"])
                if body.get("error"):
                    body["error"] = "실제 모델 또는 앱 검증에 실패했습니다."
                    kwargs["data"] = json.dumps(body, ensure_ascii=False).encode()
            response = super().request(method, url, *args, **kwargs)
            if not 200 <= response.status_code < 300:
                response.close()
                raise ValueError
            return response
        except Exception:  # noqa: BLE001 — sanitize third-party bodies before SDK logging.
            self.failed = True
            raise LangSmithReplayError("LangSmith trace 요청에 실패했습니다.") from None


class LiveModelReplayError(Exception):
    """The real model run did not pass the submission checks."""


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


def _final_decision(report: dict[str, Any] | None) -> dict[str, Any]:
    if report is None:
        return {}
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
        **({"validation": report["validation"]} if "validation" in report else {}),
        "decisions": [
            {"action": row["action"], **row["details"]}
            for row in report["trace"]
            if row["action"] in ("held", "shopping_declined")
        ],
    }


def _share_root(
    session: _ReplaySession, key: str, project_id: UUID, root: RunTree
) -> str:
    url = f"{API_URL}/api/v2/runs/{root.id}"
    headers = {"x-api-key": key}
    with session.post(
        f"{url}/share",
        headers=headers,
        json={"session_id": str(project_id), "trace_id": str(root.id)},
        timeout=10,
    ) as response:
        token = UUID(response.json()["share_token"])
    with session.get(
        url,
        headers=headers,
        params={
            "project_id": str(project_id),
            "start_time": root.start_time.isoformat(),
            "selects": "SHARE_URL",
        },
        timeout=10,
    ) as response:
        link = response.json()["share_url"]
    if link != f"{WEB_URL}/public/{token}/r":
        raise ValueError("Invalid share link")
    return link


async def share_submission_replays(
    names: tuple[str, ...],
    key: str,
    replay: Callable[[str], Awaitable[dict[str, Any]]],
    *,
    live_model: bool = False,
) -> list[tuple[str, str]]:
    if live_model:
        if (
            not names
            or len(set(names)) != len(names)
            or set(names) - set(LIVE_MODEL_CASES)
        ):
            raise LangSmithReplayError("공유할 실제 모델 사례를 확인하지 못했습니다.")
    elif len(names) != len(SUBMISSION_CASES) or set(names) != SUBMISSION_CASES:
        raise LangSmithReplayError("공유할 가상 재생 5건을 확인하지 못했습니다.")

    project = os.environ.get("LANGSMITH_PROJECT", "").strip() or "default"
    try:
        project_id = UUID(os.environ.get("LANGSMITH_PROJECT_ID", "").strip())
    except ValueError:
        raise LangSmithReplayError(
            "LangSmith 공유에는 LANGSMITH_PROJECT_ID에 프로젝트 UUID가 필요합니다."
        ) from None
    completed: list[tuple[str, RunTree]] = []

    @traceable(
        run_type="chain",
        process_inputs=lambda inputs: {
            "case": inputs["case"],
            "source": "synthetic-replay",
            **({"model": "live"} if live_model else {}),
        },
        process_outputs=_final_decision,
    )
    async def run_case(case: str) -> dict[str, Any]:
        try:
            return await replay(case)
        except Exception:
            if not live_model:
                raise
            raise LiveModelReplayError(
                "실제 모델 또는 앱 검증에 실패했습니다."
            ) from None

    session = _ReplaySession(scrub_run_errors=live_model)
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
                run_name = case + LIVE_MODEL_SUFFIX if live_model else case
                roots: list[RunTree] = []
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
                            langsmith_extra={"name": run_name, "on_end": roots.append},
                        )
                except LiveModelReplayError:
                    if session.failed:
                        raise LangSmithReplayError(
                            "LangSmith trace 요청에 실패했습니다."
                        ) from None
                    continue
                finally:
                    _SYNTHETIC_REPLAY.reset(capability)
                if session.failed:
                    raise LangSmithReplayError("LangSmith trace 요청에 실패했습니다.")
                if len(roots) != 1 or roots[0].name != run_name:
                    raise ValueError("Missing replay trace root")
                completed.append((run_name, roots[0]))
            return [
                (name, _share_root(session, key, project_id, root))
                for name, root in completed
            ]
        finally:
            client.close()
    except Exception:  # noqa: BLE001 — normalize provider and SDK failures at the boundary.
        message = (
            "실제 모델의 LangSmith 추적 또는 공유를 완료하지 못했습니다."
            if live_model
            else "LangSmith 공유를 완료하지 못했습니다. 생성한 로컬 기록을 사용할 수 있습니다."
        )
        raise LangSmithReplayError(message) from None
    finally:
        session.close()
