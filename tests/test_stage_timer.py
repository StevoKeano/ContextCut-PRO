"""Tests for monotonic StageTimer and receipt timing attachment."""

from __future__ import annotations

import time

from gate_errors import GateError
from stage_timer import (
    StageTimer,
    attach_timing_to_receipt,
    build_refusal_receipt,
    build_success_receipt,
)


def test_success_receipt_includes_stages_and_total():
    timer = StageTimer()
    with timer.stage("verify_beef_ms"):
        time.sleep(0.002)
    timer.record("ledger_or_nullifier_ms", 0.45)

    receipt = build_success_receipt({"txid": "abc123"}, timer, request_id="req-ok")
    assert receipt["ok"] is True
    assert receipt["request_id"] == "req-ok"
    assert receipt["timing_ms"]["verify_beef_ms"] >= 0.0
    assert receipt["timing_ms"]["ledger_or_nullifier_ms"] == 0.45
    assert receipt["timing_ms"]["total_ms"] >= receipt["timing_ms"]["ledger_or_nullifier_ms"]


def test_refusal_receipt_preserves_timing_even_after_exception():
    timer = StageTimer()
    with timer.stage("verify_beef_ms"):
        pass

    err = GateError("E08", "bad BEEF magic", stage="verify_beef")
    receipt = build_refusal_receipt(err, timer, request_id="req-err")
    assert receipt["ok"] is False
    assert receipt["code"] == "E08"
    assert receipt["stage"] == "verify_beef"
    assert "verify_beef_ms" in receipt["timing_ms"]
    assert receipt["timing_ms"]["total_ms"] >= 0.0


def test_attach_timing_merges_existing_keys_without_losing_total():
    timer = StageTimer()
    timer.record("spool_ms", 1.25)
    existing = {"ok": False, "code": "E11", "timing_ms": {"anchor_ms": 5.0, "total_ms": 5.0}}

    merged = attach_timing_to_receipt(existing, timer)
    assert merged["timing_ms"]["anchor_ms"] == 5.0
    assert merged["timing_ms"]["spool_ms"] == 1.25
    assert merged["timing_ms"]["total_ms"] >= 5.0
