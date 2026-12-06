"""Define the safe error and result shapes shared by the desktop adapter."""

from typing import Generic, Literal, TypeVar, TypedDict

ErrorCode = Literal[
    "INVALID_PATH",
    "INVALID_DATABASE",
    "SCHEMA_MISMATCH",
    "UNSUPPORTED_VALUE",
    "EXTRACTION_CONFLICT",
    "SNAPSHOT_MISMATCH",
    "INVALID_LABEL",
    "INVALID_INDEX",
    "NO_ACTIVE_PROJECT",
    "STALE_REVISION",
    "INVALID_SESSION",
    "IO_ERROR",
    "RECOVERY_REQUIRED",
    "APP_LOCKED",
    "INTERNAL_ERROR",
]
T = TypeVar("T")


class ErrorDetails(TypedDict):
    """Describe an error without exposing a traceback or source text.

    The desktop uses the code for recovery and shows the English message.
    """

    code: ErrorCode
    message: str
    retryable: bool


class Success(TypedDict, Generic[T]):
    """Carry the operation-specific JSON result only after it succeeds.

    An operation with no result uses null for data.
    """

    ok: Literal[True]
    data: T


class Failure(TypedDict):
    """Carry a safe error instead of operation data.

    The error always has a stable code, English message and retry flag.
    """

    ok: Literal[False]
    error: ErrorDetails


Result = Success[T] | Failure


class AnnotationError(Exception):
    """Report a recoverable or permanent error in an annotation operation.

    The message is safe to display; it must not contain a source row or a traceback.

    Args:
        code (ErrorCode): Stable code from the functional specification.
        message (str): Actionable English explanation.
        retryable (bool): Whether the operation may succeed after corrective action.
    """

    def __init__(self, code: ErrorCode, message: str, retryable: bool = False):
        """Preserve the public error fields separately from the underlying cause.

        Exception chaining is available for development, but not sent to the UI.

        Args:
            code (ErrorCode): Stable error category.
            message (str): User-facing explanation with no source text.
            retryable (bool): Whether corrective action allows another attempt.
        """
        super().__init__(message)
        self.code = code
        self.retryable = retryable

    def to_result(self) -> Failure:
        """Build the failure envelope sent over the bridge.

        The result deliberately omits the exception type, cause and traceback.

        Returns:
            (Failure) Required ok=false and error with code, message, and retryable.
        """
        return {
            "ok": False,
            "error": {
                "code": self.code,
                "message": str(self),
                "retryable": self.retryable,
            },
        }
