"""Canonical E08 / E09 / E11 error mapping with receipt and retry metadata."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ErrorPolicy:
    code: str
    http_status: int
    retryable: bool
    receipt_action: str
    spool_required: bool
    default_stage: str


POLICIES: dict[str, ErrorPolicy] = {
    "E08": ErrorPolicy(
        code="E08",
        http_status=400,
        retryable=False,
        receipt_action="refuse_invalid_payload",
        spool_required=False,
        default_stage="verify_beef",
    ),
    "E09": ErrorPolicy(
        code="E09",
        http_status=409,
        retryable=False,
        receipt_action="refuse_state_conflict",
        spool_required=True,
        default_stage="ledger_or_nullifier",
    ),
    "E11": ErrorPolicy(
        code="E11",
        http_status=503,
        retryable=True,
        receipt_action="spool_and_retry",
        spool_required=True,
        default_stage="anchor_or_storage",
    ),
}


@dataclass(frozen=True)
class GateError(Exception):
    code: str
    message: str
    stage: str | None = None
    detail: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.code not in POLICIES:
            raise ValueError(f"Unsupported gate error code: {self.code}")
        super().__init__(self.message)

    @property
    def policy(self) -> ErrorPolicy:
        return POLICIES[self.code]

    def to_receipt(
        self,
        timing_ms: dict[str, float] | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        pol = self.policy
        return {
            "ok": False,
            "code": pol.code,
            "http_status": pol.http_status,
            "retryable": pol.retryable,
            "receipt_action": pol.receipt_action,
            "spool_required": pol.spool_required,
            "stage": self.stage or pol.default_stage,
            "message": self.message,
            "request_id": request_id,
            "detail": dict(self.detail) if self.detail else {},
            "timing_ms": dict(timing_ms) if timing_ms else {},
        }


def map_exception(
    exc: BaseException,
    *,
    stage: str | None = None,
    request_id: str | None = None,
    timing_ms: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Map an exception into a unified E08 / E09 / E11 refusal receipt."""
    if isinstance(exc, GateError):
        return exc.to_receipt(timing_ms=timing_ms, request_id=request_id)

    if isinstance(exc, (ValueError, KeyError, TypeError, UnicodeDecodeError)):
        code = "E08"
    elif isinstance(exc, (PermissionError, RuntimeError)):
        code = "E09"
    else:
        code = "E11"

    return GateError(
        code=code,
        message=str(exc) or exc.__class__.__name__,
        stage=stage,
        detail={"exception_type": exc.__class__.__name__},
    ).to_receipt(timing_ms=timing_ms, request_id=request_id)
