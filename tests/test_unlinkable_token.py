import pytest

from unlinkable_token import (
    UnblindedToken,
    TokenNullifierStore,
    blind,
    generate_issuer_keypair,
    issue_blind_signature,
    unblind,
    verify_token,
)


def test_blind_sign_unblind_and_verify():
    key = generate_issuer_keypair()
    token_bytes = b"voter-token-1"
    blinded, r = blind(key, "elec-1", token_bytes)
    blinded_sig = issue_blind_signature(key, blinded)
    token = unblind(key, blinded_sig, r, token_bytes)
    assert verify_token(key, "elec-1", token) is True


def test_unlinkability_distinct_blinds():
    key = generate_issuer_keypair()
    token_bytes = b"voter-token-1"
    blinded1, r1 = blind(key, "elec-1", token_bytes)
    blinded2, r2 = blind(key, "elec-1", token_bytes)
    assert blinded1.blinded_value != blinded2.blinded_value

    sig1 = unblind(key, issue_blind_signature(key, blinded1), r1, token_bytes)
    sig2 = unblind(key, issue_blind_signature(key, blinded2), r2, token_bytes)
    assert verify_token(key, "elec-1", sig1) is True
    assert verify_token(key, "elec-1", sig2) is True


def test_reject_wrong_election_id():
    key = generate_issuer_keypair()
    token_bytes = b"voter-token-1"
    blinded, r = blind(key, "elec-1", token_bytes)
    token = unblind(key, issue_blind_signature(key, blinded), r, token_bytes)
    assert verify_token(key, "elec-2", token) is False


def test_reject_tampered_token_or_signature():
    key = generate_issuer_keypair()
    token_bytes = b"voter-token-1"
    blinded, r = blind(key, "elec-1", token_bytes)
    token = unblind(key, issue_blind_signature(key, blinded), r, token_bytes)

    tampered_token = UnblindedToken(token_bytes=b"voter-token-2", signature=token.signature)
    assert verify_token(key, "elec-1", tampered_token) is False

    tampered_sig = UnblindedToken(token_bytes=token.token_bytes, signature=token.signature + 1)
    assert verify_token(key, "elec-1", tampered_sig) is False


def test_double_spend_rejection():
    key = generate_issuer_keypair()
    store = TokenNullifierStore()
    token_bytes = b"voter-token-1"
    blinded, r = blind(key, "elec-1", token_bytes)
    token = unblind(key, issue_blind_signature(key, blinded), r, token_bytes)

    ok, nullifier_hex = store.redeem(key, "elec-1", token)
    assert ok is True
    assert nullifier_hex == token.token_bytes.hex() or len(nullifier_hex) == 64

    ok2, reason = store.redeem(key, "elec-1", token)
    assert (ok2, reason) == (False, "double_spend")

    blinded_other, r_other = blind(key, "elec-2", token_bytes)
    token_other = unblind(key, issue_blind_signature(key, blinded_other), r_other, token_bytes)
    ok3, _ = store.redeem(key, "elec-2", token_other)
    assert ok3 is True


def test_nullifier_store_sqlite_persistence(tmp_path):
    key = generate_issuer_keypair()
    token_bytes = b"voter-token-1"
    db_path = tmp_path / "nullifiers.db"

    store = TokenNullifierStore(db_path)
    blinded, r = blind(key, "elec-1", token_bytes)
    token = unblind(key, issue_blind_signature(key, blinded), r, token_bytes)

    ok, nullifier_hex = store.redeem(key, "elec-1", token)
    assert ok is True
    assert len(nullifier_hex) == 64
    store.close()

    store2 = TokenNullifierStore(db_path)
    ok2, reason = store2.redeem(key, "elec-1", token)
    assert (ok2, reason) == (False, "double_spend")

    blinded_other, r_other = blind(key, "elec-1", b"voter-token-2")
    token_other = unblind(key, issue_blind_signature(key, blinded_other), r_other, b"voter-token-2")
    ok3, nullifier_other = store2.redeem(key, "elec-1", token_other)
    assert ok3 is True
    assert len(nullifier_other) == 64
    store2.close()