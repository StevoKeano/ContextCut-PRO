"""ElGamal core for the ballot tally (stdlib only).

PILOT_P / PILOT_Q / PILOT_G are SYNTHETIC, PILOT-ONLY constants: they are
generated for tests and demos, not for production key material.
"""

import hashlib
from dataclasses import dataclass
from secrets import randbelow


# Synthetic 256-bit safe prime (pilot-only, do not use in production).
PILOT_P = 107613528217540693402983945139227276412724172905354817972320159296951011055199
PILOT_Q = (PILOT_P - 1) // 2  # 255-bit prime, so PILOT_P is a safe prime.
PILOT_G = 2  # Pilot generator.


@dataclass(frozen=True)
class GroupParams:
    p: int
    q: int
    g: int


@dataclass(frozen=True)
class ElGamalCiphertext:
    c1: int
    c2: int


def generate_keypair(seed_bytes=None):
    """Return (params, x, h) with h = g^x mod p."""
    params = GroupParams(p=PILOT_P, q=PILOT_Q, g=PILOT_G)
    if seed_bytes is not None:
        x = int.from_bytes(hashlib.sha256(seed_bytes).digest(), "big") % (params.q - 1) + 1
    else:
        x = randbelow(params.q - 1) + 1
    h = pow(params.g, x, params.p)
    return params, x, h


def encrypt_bit(params, h, bit, r=None):
    """Encrypt a single bit. Returns (ciphertext, r)."""
    if bit not in (0, 1):
        raise ValueError("bit must be 0 or 1")
    if r is None:
        r = randbelow(params.q - 1) + 1
    c1 = pow(params.g, r, params.p)
    c2 = (pow(params.g, bit, params.p) * pow(h, r, params.p)) % params.p
    return ElGamalCiphertext(c1=c1, c2=c2), r


def homomorphic_add(params, cts):
    """Multiply ciphertexts componentwise mod p."""
    c1 = 1
    c2 = 1
    for ct in cts:
        c1 = (c1 * ct.c1) % params.p
        c2 = (c2 * ct.c2) % params.p
    return ElGamalCiphertext(c1=c1, c2=c2)


def decrypt_tally(params, x, agg, max_voters):
    """Recover the tally M from an aggregated ciphertext by linear scan."""
    g = params.g
    p = params.p
    shared = pow(agg.c1, x, p)
    g_m = (agg.c2 * pow(shared, -1, p)) % p
    for m in range(max_voters + 1):
        if pow(g, m, p) == g_m:
            return m
    raise ValueError("tally not found in range")


@dataclass(frozen=True)
class ChaumPedersenORProof:
    a0: int
    b0: int
    c0: int
    z0: int
    a1: int
    b1: int
    c1: int
    z1: int


def _fiat_shamir_challenge(q: int, *items) -> int:
    return int.from_bytes(hashlib.sha256("|".join(str(x) for x in items).encode("utf-8")).digest(), "big") % q


def prove_bit(params, h, ct, bit: int, r: int, election_id: str) -> ChaumPedersenORProof:
    if bit not in (0, 1):
        raise ValueError("bit must be 0 or 1")
    p, g, q = params.p, params.g, params.q
    if bit == 0:
        c1 = randbelow(q - 1) + 1
        z1 = randbelow(q - 1) + 1
        a1 = (pow(g, z1, p) * pow(pow(ct.c1, c1, p), -1, p)) % p
        b1 = (pow(h, z1, p) * pow(pow((ct.c2 * pow(g, -1, p)) % p, c1, p), -1, p)) % p
        w = randbelow(q - 1) + 1
        a0 = pow(g, w, p)
        b0 = pow(h, w, p)
        c = _fiat_shamir_challenge(q, "cc-ballot-zk-v1", election_id, p, g, h, ct.c1, ct.c2, a0, b0, a1, b1)
        c0 = (c - c1) % q
        z0 = (w + c0 * r) % q
    else:
        c0 = randbelow(q - 1) + 1
        z0 = randbelow(q - 1) + 1
        a0 = (pow(g, z0, p) * pow(pow(ct.c1, c0, p), -1, p)) % p
        b0 = (pow(h, z0, p) * pow(pow(ct.c2, c0, p), -1, p)) % p
        w = randbelow(q - 1) + 1
        a1 = pow(g, w, p)
        b1 = pow(h, w, p)
        c = _fiat_shamir_challenge(q, "cc-ballot-zk-v1", election_id, p, g, h, ct.c1, ct.c2, a0, b0, a1, b1)
        c1 = (c - c0) % q
        z1 = (w + c1 * r) % q
    return ChaumPedersenORProof(a0=a0, b0=b0, c0=c0, z0=z0, a1=a1, b1=b1, c1=c1, z1=z1)


def verify_bit_proof(params, h, ct, proof, election_id: str) -> bool:
    p, g, q = params.p, params.g, params.q
    c = _fiat_shamir_challenge(q, "cc-ballot-zk-v1", election_id, p, g, h, ct.c1, ct.c2, proof.a0, proof.b0, proof.a1, proof.b1)
    if (proof.c0 + proof.c1) % q != c:
        return False
    if pow(g, proof.z0, p) != (proof.a0 * pow(ct.c1, proof.c0, p)) % p:
        return False
    if pow(h, proof.z0, p) != (proof.b0 * pow(ct.c2, proof.c0, p)) % p:
        return False
    if pow(g, proof.z1, p) != (proof.a1 * pow(ct.c1, proof.c1, p)) % p:
        return False
    if pow(h, proof.z1, p) != (proof.b1 * pow((ct.c2 * pow(g, -1, p)) % p, proof.c1, p)) % p:
        return False
    return True


@dataclass(frozen=True)
class TallyProof:
    a: int
    b: int
    c: int
    z: int
    decrypted_sum: int


def prove_tally(params, x: int, h: int, agg: ElGamalCiphertext, decrypted_sum: int, election_id: str) -> TallyProof:
    p, g, q = params.p, params.g, params.q
    w = randbelow(q - 1) + 1
    a = pow(g, w, p)
    b = pow(agg.c1, w, p)
    c = _fiat_shamir_challenge(q, "cc-tally-zk-v1", election_id, p, g, h, agg.c1, agg.c2, decrypted_sum, a, b)
    z = (w + c * x) % q
    return TallyProof(a=a, b=b, c=c, z=z, decrypted_sum=decrypted_sum)


def verify_tally_proof(params, h: int, agg: ElGamalCiphertext, proof: TallyProof, election_id: str) -> bool:
    p, g, q = params.p, params.g, params.q
    if proof.decrypted_sum < 0:
        return False
    c = _fiat_shamir_challenge(q, "cc-tally-zk-v1", election_id, p, g, h, agg.c1, agg.c2, proof.decrypted_sum, proof.a, proof.b)
    if proof.c != c:
        return False
    if pow(g, proof.z, p) != (proof.a * pow(h, c, p)) % p:
        return False
    if pow(agg.c1, proof.z, p) != (proof.b * pow((agg.c2 * pow(pow(g, proof.decrypted_sum, p), -1, p)) % p, c, p)) % p:
        return False
    return True