"""Tests for Digital ID device-gate mapping in device_gates.py."""

from __future__ import annotations

import pytest

from device_gates import gate_reason_to_error
from gate_errors import GateError


@pytest.mark.parametrize(
    ("reason", "expected_code", "expected_http", "expected_retryable", "expected_spool", "expected_action", "expected_stage"),
    [
        (
            "DEVICE_RETIRED",
            "E08",
            400,
            False,
            False,
            "refuse_invalid_payload",
            "verify_identity",
        ),
        (
            "STALE_EPOCH",
            "E09",
            409,
            False,
            True,
            "refuse_state_conflict",
            "ledger_or_nullifier",
        ),
        (
            "EPOCH_STORE_UNAVAILABLE",
            "E11",
            503,
            True,
            True,
            "spool_and_retry",
            "anchor_or_storage",
        ),
    ],
)
def test_known_device_gates_map_to_expected_receipt(
    reason,
    expected_code,
    expected_http,
    expected_retryable,
    expected_spool,
    expected_action,
    expected_stage,
):
    err = gate_reason_to_error(reason, detail={"device_id": "dev-01"})
    assert isinstance(err, GateError)
    receipt = err.to_receipt()

    assert receipt["ok"] is False
    assert receipt["code"] == expected_code
    assert receipt["http_status"] == expected_http
    assert receipt["retryable"] is expected_retryable
    assert receipt["spool_required"] is expected_spool
    assert receipt["receipt_action"] == expected_action
    assert receipt["stage"] == expected_stage
    assert receipt["detail"]["gate_reason"] == reason
    assert receipt["detail"]["device_id"] == "dev-01"


def test_gate_reason_normalizes_case_and_whitespace():
    err = gate_reason_to_error("  stale_epoch \n", message="Epoch lagged")
    receipt = err.to_receipt()

    assert receipt["code"] == "E09"
    assert receipt["stage"] == "ledger_or_nullifier"
    assert receipt["message"] == "Epoch lagged"
    assert receipt["detail"]["gate_reason"] == "STALE_EPOCH"


@pytest.mark.parametrize("unknown_reason", ["", "   ", "UNKNOWN_GATE", "REVOKED_KEY"])
def test_unknown_gate_reason_fails_closed_to_e08(unknown_reason):
    with pytest.raises(GateError) as exc_info:
        gate_reason_to_error(unknown_reason, detail={"probe": True})

    err = exc_info.value
    receipt = err.to_receipt()

    assert err.code == "E08"
    assert receipt["ok"] is False
    assert receipt["code"] == "E08"
    assert receipt["http_status"] == 400
    assert receipt["retryable"] is False
    assert receipt["spool_required"] is False
    assert receipt["stage"] == "verify_identity"
    assert receipt["detail"]["gate_reason"] == unknown_reason
    assert receipt["detail"]["probe"] is True
