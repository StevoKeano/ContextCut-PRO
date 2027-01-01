"""BSV SPV verification helpers (stdlib only)."""

from __future__ import annotations

import re
from dataclasses import dataclass

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class SpvVerificationError(ValueError):
    """Raised when SPV inputs fail validation."""


@dataclass(frozen=True)
class ScriptOutputSpec:
    commitment_hex: str
    lock_script_asm: str
    satoshis: int
    mode: str


def _validate_hex64(value: str, field: str) -> str:
    if not isinstance(value, str):
        raise SpvVerificationError(f"{field} must be a string")
    normalized = value.strip().lower()
    if not _HEX64_RE.match(normalized):
        raise SpvVerificationError(f"{field} must be 64 hex characters (lowercase)")
    return normalized


def build_per_event_output(
    commitment_hex: str,
    satoshis: int = 1,
    per_event_enabled: bool = False,
) -> ScriptOutputSpec:
    """Build a per-event script output spec from a commitment hash."""
    commitment = _validate_hex64(commitment_hex, "commitment_hex")

    if not isinstance(satoshis, int) or isinstance(satoshis, bool):
        raise SpvVerificationError("satoshis must be a positive integer")
    if satoshis <= 0:
        raise SpvVerificationError("satoshis must be positive")

    mode = "p2pk_commit_v1" if per_event_enabled else "disabled_noop"
    lock_script_asm = (
        f"OP_DUP OP_HASH160 {commitment[:40]} OP_EQUALVERIFY OP_CHECKSIG"
    )

    return ScriptOutputSpec(
        commitment_hex=commitment,
        lock_script_asm=lock_script_asm,
        satoshis=satoshis,
        mode=mode,
    )


def evaluate_spv_state(
    txid: str,
    merkle_valid: bool,
    header_valid: bool,
    confirmations: int,
    reorg_detected: bool = False,
) -> str:
    """Evaluate SPV verification state for a transaction."""
    _validate_hex64(txid, "txid")

    if reorg_detected:
        return "reorg_invalidated"
    if not isinstance(confirmations, int) or isinstance(confirmations, bool):
        raise SpvVerificationError("confirmations must be a non-negative integer")
    if confirmations <= 0:
        return "pending"
    if merkle_valid and header_valid:
        return "confirmed"
    return "not_verified"