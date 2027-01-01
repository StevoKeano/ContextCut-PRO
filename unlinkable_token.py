"""Synthetic / pilot-only RSA blind-signature eligibility token module.

This module is a self-contained pilot implementation using only the Python
standard library. It demonstrates a deterministic blind-signature flow:

    client blinds a token -> issuer blind-signs -> client unblinds ->
    verifier checks the signature -> redemption records a nullifier.

The hardcoded pilot keypair below is intentionally small and synthetic.
Do NOT use it for production secrets.
"""

from __future__ import annotations

import hashlib
import math
import secrets
import sqlite3
from dataclasses import dataclass
from pathlib import Path


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IssuerKeypair:
    n: int
    e: int
    d: int


@dataclass(frozen=True)
class BlindedToken:
    blinded_value: int


@dataclass(frozen=True)
class UnblindedToken:
    token_bytes: bytes
    signature: int


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_probable_prime(n: int, k: int = 16) -> bool:
    if n < 2:
        return False
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29):
        if n == p:
            return True
        if n % p == 0:
            return False
    r, d = 0, n - 1
    while d % 2 == 0:
        r += 1
        d //= 2
    for _ in range(k):
        a = secrets.randbelow(n - 3) + 2
        x = pow(a, d, n)
        if x == 1 or x == n - 1:
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True

def _gen_prime(bits: int) -> int:
    while True:
        cand = secrets.randbits(bits) | (1 << (bits - 1)) | 1
        if _is_probable_prime(cand):
            return cand

def generate_issuer_keypair(bits: int = 512) -> IssuerKeypair:
    e = 65537
    half = bits // 2
    while True:
        p = _gen_prime(half)
        q = _gen_prime(half)
        if p == q:
            continue
        phi = (p - 1) * (q - 1)
        if math.gcd(e, phi) == 1:
            return IssuerKeypair(n=p * q, e=e, d=pow(e, -1, phi))


def _hash_to_int(token_bytes: bytes, n: int, election_id: str) -> int:
    """SHA-256 over the domain-separated message, reduced mod n."""
    prefix = f"keangauss-blind-v1|{election_id}|".encode()
    digest = hashlib.sha256(prefix + token_bytes).digest()
    value = int.from_bytes(digest, "big") % n
    if value < 2:
        value = 2
    return value


def blind(key: IssuerKeypair, election_id: str, token_bytes: bytes) -> tuple[BlindedToken, int]:
    """Blind the token hash with a random blinding factor r."""
    r = secrets.randbelow(key.n - 2) + 2  # r in [2, n-1]
    while _gcd(r, key.n) != 1:
        r = secrets.randbelow(key.n - 2) + 2
    m = _hash_to_int(token_bytes, key.n, election_id)
    blinded = (m * pow(r, key.e, key.n)) % key.n
    return (BlindedToken(blinded), r)


def issue_blind_signature(key: IssuerKeypair, blinded: BlindedToken) -> int:
    """Issuer signs the blinded value. The issuer never sees token_bytes or r."""
    return pow(blinded.blinded_value, key.d, key.n)


def unblind(key: IssuerKeypair, blinded_sig: int, r: int, token_bytes: bytes) -> UnblindedToken:
    """Remove the blinding factor to obtain the final signature."""
    sig = (blinded_sig * pow(r, -1, key.n)) % key.n
    return UnblindedToken(token_bytes=token_bytes, signature=sig)


def verify_token(key: IssuerKeypair, election_id: str, token: UnblindedToken) -> bool:
    """Verify an unblinded token signature against the election domain."""
    return pow(token.signature, key.e, key.n) == _hash_to_int(
        token.token_bytes, key.n, election_id
    )


def _gcd(a: int, b: int) -> int:
    while b:
        a, b = b, a % b
    return a


# ---------------------------------------------------------------------------
# Nullifier store
# ---------------------------------------------------------------------------


class TokenNullifierStore:
    """Nullifier store with optional SQLite persistence."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._db_path = db_path
        if db_path is None:
            self._nullifiers: set[str] = set()
            self._conn: sqlite3.Connection | None = None
        else:
            self._nullifiers = set()
            self._conn = sqlite3.connect(str(db_path))
            if str(db_path) != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS token_nullifiers (
                    election_id TEXT NOT NULL,
                    nullifier_hex TEXT NOT NULL,
                    PRIMARY KEY (election_id, nullifier_hex)
                )
                """
            )
            self._conn.commit()

    def redeem(self, key: IssuerKeypair, election_id: str, token: UnblindedToken) -> tuple[bool, str]:
        """Verify the token and record its nullifier, rejecting double spends."""
        if not verify_token(key, election_id, token):
            return (False, "invalid_signature")
        nullifier = hashlib.sha256(
            f"{election_id}|".encode() + token.token_bytes
        ).hexdigest()
        if self._conn is None:
            if nullifier in self._nullifiers:
                return (False, "double_spend")
            self._nullifiers.add(nullifier)
            return (True, nullifier)
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO token_nullifiers (election_id, nullifier_hex) VALUES (?, ?)",
            (election_id, nullifier),
        )
        self._conn.commit()
        if cur.rowcount == 0:
            return (False, "double_spend")
        return (True, nullifier)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "TokenNullifierStore":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()