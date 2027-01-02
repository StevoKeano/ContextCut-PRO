"""Tests attaching StageTimer metrics to device-gate refusal receipts."""

from __future__ import annotations

import time

from device_gates import gate_reason_to_error
from stage_timer import StageTimer, attach_timing_to_receipt


def _build_gate_refusal_receipt(
    reason: str,
    timer: StageTimer,
    *,
    request_id: str | None = None,
    detail: dict[str, object] | None = None,
) -> dict[str, object]:
    try:
        err = gate_reason_to_error(reason, detail=detail)
    except Exception as exc:
        err = exc
    receipt = err.to_receipt()
    receipt["request_id"] = request_id
    return attach_timing_to_receipt(receipt, timer, overwrite=True)


def test_gate_refusal_receipts_attach_epoch_lookup_and_request_id():
    cases = [
        ("DEVICE_RETIRED", "E08", False, False),
        ("STALE_EPOCH", "E09", False, True),
        ("EPOCH_STORE_UNAVAILABLE", "E11", True, True),
    ]
    for reason, expected_code, expected_retry, expected_spool in cases:
        timer = StageTimer()
        with timer.stage("epoch_lookup_ms"):
            time.sleep(0.001)

        receipt = _build_gate_refusal_receipt(
            reason,
            timer,
            request_id=f"req-{reason.lower()}",
            detail={"device_id": "dev-01"},
        )
        assert receipt["ok"] is False
        assert receipt["code"] == expected_code
        assert receipt["retryable"] is expected_retry
        assert receipt["spool_required"] is expected_spool
        assert receipt["request_id"] == f"req-{reason.lower()}"
        assert receipt["timing_ms"]["epoch_lookup_ms"] >= 0.0
        assert receipt["timing_ms"]["total_ms"] >= receipt["timing_ms"]["epoch_lookup_ms"]


def test_unknown_gate_reason_still_gets_timing_and_e08():
    timer = StageTimer()
    timer.record("epoch_lookup_ms", 0.35)

    receipt = _build_gate_refusal_receipt("BOGUS_GATE", timer, request_id="req-bogus")
    assert receipt["ok"] is False
    assert receipt["code"] == "E08"
    assert receipt["spool_required"] is False
    assert receipt["request_id"] == "req-bogus"
    assert receipt["timing_ms"]["epoch_lookup_ms"] == 0.35
    assert receipt["timing_ms"]["total_ms"] >= 0.35
