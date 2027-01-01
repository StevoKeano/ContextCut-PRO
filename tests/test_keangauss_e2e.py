import pytest

from unlinkable_token import (
    generate_issuer_keypair,
    blind,
    issue_blind_signature,
    unblind,
    TokenNullifierStore,
)
from ballot_crypto import (
    generate_keypair,
    encrypt_bit,
    prove_bit,
    verify_bit_proof,
    homomorphic_add,
    decrypt_tally,
    prove_tally,
    verify_tally_proof,
)
from bsv_script_state import (
    ElectionState,
    hash_state,
    build_locking_script,
    build_unlocking_script,
    sign_transition,
    eval_state_transition,
)

ELECTION_ID = "elec-e2e-1"
SECRET = b"admin-secret"
SIGNER_PUBKEY_HEX = "02" + "aa" * 32
BALLOT_BITS = [1, 0, 1, 1, 0]


def _state(phase, version):
    s = ElectionState(ELECTION_ID, phase, "", version)
    return ElectionState(s.election_id, s.phase, hash_state(s), s.version)


def test_full_election_lifecycle_e2e(tmp_path):
    issuer_key = generate_issuer_keypair()
    params, x, h = generate_keypair()

    open_v1 = _state("OPEN", 1)
    locking_script = build_locking_script(open_v1, SIGNER_PUBKEY_HEX)

    store = TokenNullifierStore(tmp_path / "e2e_nullifiers.db")
    ciphertexts = []
    for i, bit in enumerate(BALLOT_BITS):
        token_bytes = f"voter-{i}".encode()
        blinded, r = blind(issuer_key, ELECTION_ID, token_bytes)
        sig = issue_blind_signature(issuer_key, blinded)
        token = unblind(issuer_key, sig, r, token_bytes)
        ok, nullifier_hex = store.redeem(issuer_key, ELECTION_ID, token)
        assert ok is True
        assert isinstance(nullifier_hex, str) and nullifier_hex

        ct, ct_r = encrypt_bit(params, h, bit)
        proof = prove_bit(params, h, ct, bit, ct_r, ELECTION_ID)
        assert verify_bit_proof(params, h, ct, proof, ELECTION_ID) is True
        ciphertexts.append(ct)
    store.close()

    closed_v2 = _state("CLOSED", 2)
    sig_hex = sign_transition(SECRET, open_v1, closed_v2)
    unlocking = build_unlocking_script(closed_v2, SIGNER_PUBKEY_HEX, sig_hex)
    assert eval_state_transition(locking_script, unlocking, SECRET) == (True, "ok")

    agg = homomorphic_add(params, ciphertexts)
    assert decrypt_tally(params, x, agg, max_voters=5) == 3
    tally_proof = prove_tally(params, x, h, agg, 3, ELECTION_ID)
    assert verify_tally_proof(params, h, agg, tally_proof, ELECTION_ID) is True

    tallied_v3 = _state("TALLIED", 3)
    sig_hex2 = sign_transition(SECRET, closed_v2, tallied_v3)
    unlocking2 = build_unlocking_script(tallied_v3, SIGNER_PUBKEY_HEX, sig_hex2)
    closed_locking = build_locking_script(closed_v2, SIGNER_PUBKEY_HEX)
    assert eval_state_transition(closed_locking, unlocking2, SECRET) == (True, "ok")


def test_e2e_nullifier_persistence_across_restart(tmp_path):
    issuer_key = generate_issuer_keypair()
    db_path = tmp_path / "e2e_nullifiers.db"

    token_bytes = b"voter-0"
    blinded, r = blind(issuer_key, ELECTION_ID, token_bytes)
    sig = issue_blind_signature(issuer_key, blinded)
    token = unblind(issuer_key, sig, r, token_bytes)

    store = TokenNullifierStore(db_path)
    ok, nullifier_hex = store.redeem(issuer_key, ELECTION_ID, token)
    assert ok is True and nullifier_hex
    store.close()

    store2 = TokenNullifierStore(db_path)
    try:
        ok, reason = store2.redeem(issuer_key, ELECTION_ID, token)
        assert (ok, reason) == (False, "double_spend")

        fresh_token_bytes = b"voter-1"
        blinded2, r2 = blind(issuer_key, ELECTION_ID, fresh_token_bytes)
        sig2 = issue_blind_signature(issuer_key, blinded2)
        fresh_token = unblind(issuer_key, sig2, r2, fresh_token_bytes)
        ok2, nullifier_hex2 = store2.redeem(issuer_key, ELECTION_ID, fresh_token)
        assert ok2 is True and nullifier_hex2
    finally:
        store2.close()


def test_e2e_rejects_double_spend_and_bad_proof():
    issuer_key = generate_issuer_keypair()
    params, _x, h = generate_keypair()

    token_bytes = b"voter-0"
    blinded, r = blind(issuer_key, ELECTION_ID, token_bytes)
    sig = issue_blind_signature(issuer_key, blinded)
    token = unblind(issuer_key, sig, r, token_bytes)

    store = TokenNullifierStore()
    ok, nullifier_hex = store.redeem(issuer_key, ELECTION_ID, token)
    assert ok is True and nullifier_hex
    ok, reason = store.redeem(issuer_key, ELECTION_ID, token)
    assert (ok, reason) == (False, "double_spend")

    ct, ct_r = encrypt_bit(params, h, 1)
    proof = prove_bit(params, h, ct, 1, ct_r, ELECTION_ID)
    tampered = type(ct)(c1=ct.c1, c2=ct.c2 + 1)
    assert verify_bit_proof(params, h, tampered, proof, ELECTION_ID) is False