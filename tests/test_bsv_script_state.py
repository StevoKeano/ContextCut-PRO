import pytest

from bsv_script_state import (
    ElectionState,
    hash_state,
    build_locking_script,
    build_unlocking_script,
    sign_transition,
    eval_state_transition,
)

SECRET = b"pilot-secret"
PUBKEY = "ab" * 33


def make_state(election_id: str, phase: str, version: int) -> ElectionState:
    state = ElectionState(
        election_id=election_id, phase=phase, state_hash="", version=version
    )
    return ElectionState(
        election_id=state.election_id,
        phase=state.phase,
        state_hash=hash_state(state),
        version=state.version,
    )


def transition(prev: ElectionState, next_phase: str, next_version: int) -> tuple:
    nxt = make_state(prev.election_id, next_phase, next_version)
    lock = build_locking_script(prev, PUBKEY)
    unlock = build_unlocking_script(nxt, PUBKEY, sign_transition(SECRET, prev, nxt))
    return lock, unlock


def test_valid_lifecycle_open_to_closed_to_tallied():
    open_state = make_state("election-1", "OPEN", 1)
    closed_state = make_state("election-1", "CLOSED", 2)
    tallied_state = make_state("election-1", "TALLIED", 3)

    lock1, unlock1 = transition(open_state, "CLOSED", 2)
    assert eval_state_transition(lock1, unlock1, SECRET) == (True, "ok")

    lock2, unlock2 = transition(closed_state, "TALLIED", 3)
    assert eval_state_transition(lock2, unlock2, SECRET) == (True, "ok")


def test_reject_invalid_phase_skip():
    open_state = make_state("election-1", "OPEN", 1)
    lock, unlock = transition(open_state, "TALLIED", 2)
    ok, reason = eval_state_transition(lock, unlock, SECRET)
    assert ok is False
    assert reason == "invalid phase transition"


def test_reject_version_regression_or_skip():
    open_state = make_state("election-1", "OPEN", 1)

    lock, unlock = transition(open_state, "CLOSED", 3)
    assert eval_state_transition(lock, unlock, SECRET) == (False, "version not incremented")

    lock, unlock = transition(open_state, "CLOSED", 1)
    assert eval_state_transition(lock, unlock, SECRET) == (False, "version not incremented")


def test_reject_bad_signature_or_wrong_signer():
    open_state = make_state("election-1", "OPEN", 1)
    closed_state = make_state("election-1", "CLOSED", 2)

    lock = build_locking_script(open_state, PUBKEY)
    unlock = build_unlocking_script(
        closed_state, PUBKEY, sign_transition(b"wrong-secret", open_state, closed_state)
    )
    assert eval_state_transition(lock, unlock, SECRET)[0] is False

    unlock = build_unlocking_script(
        closed_state, "cd" * 33, sign_transition(SECRET, open_state, closed_state)
    )
    assert eval_state_transition(lock, unlock, SECRET) == (False, "signer_pubkey_hex mismatch")


def test_reject_tampered_state_hash_and_election_id():
    open_state = make_state("election-1", "OPEN", 1)
    closed_state = make_state("election-1", "CLOSED", 2)

    lock = build_locking_script(open_state, PUBKEY)
    tampered = ElectionState(
        election_id=closed_state.election_id,
        phase=closed_state.phase,
        state_hash="ff" * 32,
        version=closed_state.version,
    )
    unlock = build_unlocking_script(
        tampered, PUBKEY, sign_transition(SECRET, open_state, closed_state)
    )
    assert eval_state_transition(lock, unlock, SECRET) == (False, "next_state_hash mismatch")

    other = make_state("election-2", "CLOSED", 2)
    unlock = build_unlocking_script(
        other, PUBKEY, sign_transition(SECRET, open_state, closed_state)
    )
    assert eval_state_transition(lock, unlock, SECRET) == (False, "election_id mismatch")


def test_reject_malformed_locking_script():
    open_state = make_state("election-1", "OPEN", 1)
    closed_state = make_state("election-1", "CLOSED", 2)

    lock = build_locking_script(open_state, PUBKEY)
    unlock = build_unlocking_script(
        closed_state, PUBKEY, sign_transition(SECRET, open_state, closed_state)
    )

    bad_op = list(lock)
    bad_op[-1] = "OP_WRONG"
    assert eval_state_transition(bad_op, unlock, SECRET) == (False, "missing OP_CHECKSTATE")

    bad_magic = list(lock)
    bad_magic[0] = "00" * 8
    assert eval_state_transition(bad_magic, unlock, SECRET) == (False, "magic mismatch")

    assert eval_state_transition(lock[:-1], unlock, SECRET) == (False, "locking_script: bad length")