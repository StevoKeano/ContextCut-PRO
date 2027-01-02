"""Digital ID device-gate mapping onto ContextCut-PRO E08 / E09 / E11 errors."""

from __future__ import annotations

from gate_errors import GateError

DEVICE_GATE_MAP: dict[str, tuple[str, str]] = {
    "DEVICE_RETIRED": ("E08", "verify_identity"),
    "STALE_EPOCH": ("E09", "ledger_or_nullifier"),
    "EPOCH_STORE_UNAVAILABLE": ("E11", "anchor_or_storage"),
}


def gate_reason_to_error(
    reason: str,
    *,
    message: str | None = None,
    detail: dict[str, object] | None = None,
) -> GateError:
    key = reason.strip().upper()
    if key not in DEVICE_GATE_MAP:
        raise GateError(
            "E08",
            message or f"Unrecognized device gate reason: {reason}",
            stage="verify_identity",
            detail={"gate_reason": reason, **(detail or {})},
        )
    code, stage = DEVICE_GATE_MAP[key]
    merged_detail = {"gate_reason": key, **(detail or {})}
    return GateError(
        code=code,
        message=message or f"Access denied by device gate: {key}",
        stage=stage,
        detail=merged_detail,
    )
