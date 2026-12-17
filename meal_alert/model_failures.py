"""Classify model call failures without keeping provider response data."""

from typing import Literal

FailureKind = Literal[
    "auth", "quota", "network", "provider", "request", "other", "interrupted"
]


class ModelCallError(Exception):
    def __init__(self, kind: FailureKind):
        super().__init__("모델 응답을 받지 못했어요.")
        self.kind: FailureKind = kind


def classify_model_failure(error: Exception) -> FailureKind:
    for _ in range(5):
        status = getattr(error, "status_code", None)
        if not isinstance(status, int):
            status = getattr(error, "code", None)
        if not isinstance(status, int):
            status = getattr(getattr(error, "response", None), "status_code", None)

        error_names = {base.__name__ for base in type(error).__mro__}
        if status in (401, 403) or error_names & {
            "AuthenticationError",
            "PermissionDenied",
            "PermissionDeniedError",
            "Unauthenticated",
        }:
            return "auth"
        if status == 429 or error_names & {
            "RateLimitError",
            "ResourceExhausted",
            "TooManyRequests",
        }:
            return "quota"
        if (
            status in (408, 504)
            or isinstance(error, (TimeoutError, ConnectionError))
            or error_names
            & {
                "APIConnectionError",
                "APITimeoutError",
                "ConnectError",
                "TimeoutException",
                "DeadlineExceeded",
            }
        ):
            return "network"
        if isinstance(status, int) and 500 <= status <= 599:
            return "provider"
        if status == 400 or error_names & {"BadRequestError", "InvalidArgument"}:
            return "request"

        cause = error.__cause__ or error.__context__
        if not isinstance(cause, Exception) or cause is error:
            break
        error = cause
    return "other"
