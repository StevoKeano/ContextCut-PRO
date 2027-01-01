import pytest

from ballot_crypto import (
    generate_keypair,
    encrypt_bit,
    homomorphic_add,
    decrypt_tally,
    prove_bit,
    verify_bit_proof,
    prove_tally,
    verify_tally_proof,
)


def test_generate_keypair_deterministic():
    params, x1, h1 = generate_keypair(seed_bytes=b"seed-a")
    _, x2, h2 = generate_keypair(seed_bytes=b"seed-a")
    assert (x1, h1) == (x2, h2)
    assert x1 > 0
    _, x3, h3 = generate_keypair(seed_bytes=b"seed-b")
    assert (x3, h3) != (x1, h1)


def test_encrypt_bit_rejects_invalid():
    params, _, h = generate_keypair()
    with pytest.raises(ValueError):
        encrypt_bit(params, h, 2)
    with pytest.raises(ValueError):
        encrypt_bit(params, h, -1)


def test_bit_proof_valid_0_and_1():
    params, x, h = generate_keypair()
    for bit in (0, 1):
        ct, r = encrypt_bit(params, h, bit)
        proof = prove_bit(params, h, ct, bit, r, "elec-1")
        assert verify_bit_proof(params, h, ct, proof, "elec-1")


def test_bit_proof_rejects_wrong_election_or_tampered_ct():
    params, x, h = generate_keypair()
    ct, r = encrypt_bit(params, h, 1)
    proof = prove_bit(params, h, ct, 1, r, "elec-1")
    assert not verify_bit_proof(params, h, ct, proof, "elec-2")
    tampered = type(ct)(c1=ct.c1, c2=ct.c2 + 1)
    assert not verify_bit_proof(params, h, tampered, proof, "elec-1")


def test_homomorphic_tally_and_proof():
    params, x, h = generate_keypair()
    bits = [1, 0, 1, 1, 0]
    cts = []
    for bit in bits:
        ct, r = encrypt_bit(params, h, bit)
        assert verify_bit_proof(params, h, ct, prove_bit(params, h, ct, bit, r, "elec-1"), "elec-1")
        cts.append(ct)
    agg = homomorphic_add(params, cts)
    assert decrypt_tally(params, x, agg, max_voters=5) == 3
    proof = prove_tally(params, x, h, agg, 3, "elec-1")
    assert verify_tally_proof(params, h, agg, proof, "elec-1")


def test_tally_proof_rejects_wrong_sum():
    params, x, h = generate_keypair()
    agg = homomorphic_add(params, [encrypt_bit(params, h, b)[0] for b in (1, 0, 1, 1, 0)])
    proof = prove_tally(params, x, h, agg, 3, "elec-1")
    assert not verify_tally_proof(params, h, agg, type(proof)(a=proof.a, b=proof.b, c=proof.c, z=proof.z, decrypted_sum=2), "elec-1")
    assert not verify_tally_proof(params, h, agg, type(proof)(a=proof.a, b=proof.b, c=proof.c, z=proof.z, decrypted_sum=4), "elec-1")