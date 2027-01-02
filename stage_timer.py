"""Monotonic stage-timing helper for ContextCut-PRO receipts."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from gate_errors import GateError, map_exception


@dataclass
class StageTimer:
    """Collects non-negative stage durations using time.perf_counter()."""

    stages_ms: dict[str, float] = field(default_factory=dict)
    _start: float = field(default_factory=time.perf_counter, repr=False)

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        t0 = time.perf_counter()
        try:
            yield
        finally:
            elapsed_ms = max(0.0, (time.perf_counter() - t0) * 1000.0)
            self.stages_ms[name] = round(self.stages_ms.get(name, 0.0) + elapsed_ms, 3)

    def record(self, name: str, elapsed_ms: float) -> None:
        self.stages_ms[name] = round(max(0.0, float(elapsed_ms)), 3)

    def snapshot(self) -> dict[str, float]:
        total_ms = round(max(0.0, (time.perf_counter() - self._start) * 1000.0), 3)
        out = dict(self.stages_ms)
        out["total_ms"] = max(total_ms, round(sum(out.values()), 3))
        return out


def attach_timing_to_receipt(
    receipt: dict[str, Any],
    timer: StageTimer,
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Attach timing_ms to a success or refusal receipt without dropping existing keys."""
    snap = timer.snapshot()
    if overwrite or not receipt.get("timing_ms"):
        receipt["timing_ms"] = snap
    else:
        merged = dict(snap)
        merged.update(receipt["timing_ms"])
        merged["total_ms"] = max(snap["total_ms"], float(merged.get("total_ms", 0.0)))
        receipt["timing_ms"] = merged
    return receipt


def build_success_receipt(
    payload: dict[str, Any],
    timer: StageTimer,
    *,
    request_id: str | None = None,
) -> dict[str, Any]:
    receipt = {
        "ok": True,
        "request_id": request_id,
        **payload,
    }
    return attach_timing_to_receipt(receipt, timer, overwrite=True)


def build_refusal_receipt(
    exc: BaseException,
    timer: StageTimer,
    *,
    stage: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    snap = timer.snapshot()
    resolved_stage = stage or (exc.stage if isinstance(exc, GateError) else None)
    receipt = map_exception(
        exc,
        stage=resolved_stage,
        request_id=request_id,
        timing_ms=snap,
    )
    return attach_timing_to_receipt(receipt, timer, overwrite=True)
