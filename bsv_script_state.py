"""Minimal, deterministic BSV Script state-transition model and stack evaluator.

Models an election lifecycle (OPEN -> CLOSED -> TALLIED) as a BSV-style
locking/unlocking script pair, evaluated with a deterministic pilot
signature substitute (HMAC-SHA256) in place of real secp256k1 CHECKSIG.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass

VALID_TRANSITIONS = {"OPEN": ("CLOSED",), "CLOSED": ("TALLIED",), "TALLIED": ()}
ELECTION_LOCK_MAGIC = b"KGAUSS_STATE_V1"


@dataclass(frozen=True)
class ElectionState:
    election_id: str
    phase: str
    state_hash: str
    version: int


def hash_state(state: ElectionState) -> str:
    """SHA-256 over canonical JSON of the state fields."""
    payload = json.dumps(
        {
            "election_id": state.election_id,
            "phase": state.phase,
            "version": state.version,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_locking_script(state: ElectionState, expected_pubkey_hex: str) -> list[str]:
    return [
        ELECTION_LOCK_MAGIC.hex(),
        state.election_id,
        state.phase,
        state.state_hash,
        str(state.version),
        expected_pubkey_hex,
        "OP_CHECKSTATE",
    ]


def build_unlocking_script(
    next_state: ElectionState, signer_pubkey_hex: str, sig_hex: str
) -> list[str]:
    return [
        next_state.election_id,
        next_state.phase,
        next_state.state_hash,
        str(next_state.version),
        signer_pubkey_hex,
        sig_hex,
    ]


def sign_transition(
    secret: bytes, prev_state: ElectionState, next_state: ElectionState
) -> str:
    """Deterministic pilot substitute for real secp256k1 CHECKSIG.

    Signs HMAC-SHA256 over the canonical transition message using `secret`
    as the key. This is NOT a real ECDSA signature; it exists so the
    evaluator can verify transitions deterministically in the pilot.
    """
    message = (
        f"{prev_state.state_hash}|{next_state.state_hash}|"
        f"{next_state.phase}|{next_state.version}"
    )
    return hmac.new(secret, message.encode("utf-8"), hashlib.sha256).hexdigest()


def eval_state_transition(
    locking_script: list[str], unlocking_script: list[str], expected_secret: bytes
) -> tuple[bool, str]:
    if len(locking_script) != 7:
        return (False, "locking_script: bad length")
    if len(unlocking_script) != 6:
        return (False, "unlocking_script: bad length")

    magic_hex, lock_election_id, prev_phase, prev_state_hash, prev_version_str, expected_pubkey_hex, op_checkstate = (
        locking_script
    )
    (
        next_election_id,
        next_phase,
        next_state_hash,
        next_version_str,
        signer_pubkey_hex,
        sig_hex,
    ) = unlocking_script

    if magic_hex != ELECTION_LOCK_MAGIC.hex():
        return (False, "magic mismatch")
    if op_checkstate != "OP_CHECKSTATE":
        return (False, "missing OP_CHECKSTATE")

    if next_election_id != lock_election_id:
        return (False, "election_id mismatch")

    if next_phase not in VALID_TRANSITIONS.get(prev_phase, ()):
        return (False, "invalid phase transition")

    try:
        prev_version = int(prev_version_str)
        next_version = int(next_version_str)
    except ValueError:
        return (False, "version not an integer")

    if next_version != prev_version + 1:
        return (False, "version not incremented")

    next_state = ElectionState(
        election_id=next_election_id,
        phase=next_phase,
        state_hash=next_state_hash,
        version=next_version,
    )
    if next_state_hash != hash_state(next_state):
        return (False, "next_state_hash mismatch")

    if signer_pubkey_hex != expected_pubkey_hex:
        return (False, "signer_pubkey_hex mismatch")

    expected_sig = sign_transition(
        expected_secret,
        ElectionState(
            election_id=lock_election_id,
            phase=prev_phase,
            state_hash=prev_state_hash,
            version=prev_version,
        ),
        next_state,
    )
    if not hmac.compare_digest(sig_hex, expected_sig):
        return (False, "invalid signature")

    return (True, "ok")