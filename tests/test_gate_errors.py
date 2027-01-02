"""Tests for canonical E08 / E09 / E11 error mapping and receipt metadata."""

from __future__ import annotations

import sqlite3

import pytest

from gate_errors import GateError, POLICIES, map_exception


def test_policy_table_matches_contract():
    assert POLICIES["E08"].http_status == 400
    assert POLICIES["E08"].retryable is False
    assert POLICIES["E08"].spool_required is False

    assert POLICIES["E09"].http_status == 409
    assert POLICIES["E09"].retryable is False
    assert POLICIES["E09"].spool_required is True

    assert POLICIES["E11"].http_status == 503
    assert POLICIES["E11"].retryable is True
    assert POLICIES["E11"].spool_required is True


def test_gate_error_rejects_unknown_code():
    with pytest.raises(ValueError, match="Unsupported gate error code"):
        GateError(code="E99", message="bad")


def test_map_exception_e08_e09_e11_and_receipt_parity():
    r08 = map_exception(ValueError("bad BEEF magic"), request_id="req-1", timing_ms={"verify_beef_ms": 1.2})
    assert r08["code"] == "E08"
    assert r08["http_status"] == 400
    assert r08["retryable"] is False
    assert r08["spool_required"] is False
    assert r08["stage"] == "verify_beef"
    assert r08["timing_ms"]["verify_beef_ms"] == 1.2

    r09 = map_exception(RuntimeError("nullifier already spent"), stage="ledger_or_nullifier")
    assert r09["code"] == "E09"
    assert r09["http_status"] == 409
    assert r09["retryable"] is False
    assert r09["spool_required"] is True
    assert r09["receipt_action"] == "refuse_state_conflict"

    r11 = map_exception(sqlite3.OperationalError("database is locked"), stage="spool_ms")
    assert r11["code"] == "E11"
    assert r11["http_status"] == 503
    assert r11["retryable"] is True
    assert r11["spool_required"] is True
    assert r11["receipt_action"] == "spool_and_retry"


def test_explicit_gate_error_preserves_detail_and_request_id():
    err = GateError(
        code="E09",
        message="proposal nonce replay",
        stage="custody_execute",
        detail={"proposal_id": "p-1"},
    )
    receipt = err.to_receipt(request_id="req-42", timing_ms={"total_ms": 3.5})
    assert receipt["code"] == "E09"
    assert receipt["request_id"] == "req-42"
    assert receipt["detail"] == {"proposal_id": "p-1"}
    assert receipt["timing_ms"] == {"total_ms": 3.5}
