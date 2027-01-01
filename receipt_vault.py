"""Receipt vault: hiding commitments and SQLite persistence (stdlib only)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from dataclasses import dataclass


class ReceiptVaultError(ValueError):
    """Raised for invalid claims, salts, or commitments."""


@dataclass(frozen=True)
class CommitmentOpening:
    domain: str
    salt_hex: str
    commitment_hex: str
    claim_digest_hex: str


def _hmac_key_bytes(hmac_key) -> bytes:
    if hmac_key is None:
        raise ReceiptVaultError("hmac_key must be a non-blank string")
    if isinstance(hmac_key, (bytes, bytearray)):
        if not hmac_key:
            raise ReceiptVaultError("hmac_key must be a non-blank string")
        return bytes(hmac_key)
    if isinstance(hmac_key, str):
        if not hmac_key.strip():
            raise ReceiptVaultError("hmac_key must be a non-blank string")
        return hmac_key.encode("utf-8")
    raise ReceiptVaultError("hmac_key must be a non-blank string")


def _claim_bytes(canonical_claim: str) -> bytes:
    if not isinstance(canonical_claim, str) or not canonical_claim.strip():
        raise ReceiptVaultError("canonical_claim must be a non-blank string")
    return canonical_claim.encode("utf-8")


def _commitment_hex(domain: str, salt_hex: str, canonical_claim: str) -> str:
    payload = f"{domain}|{salt_hex}|{canonical_claim}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def make_hiding_commitment(
    canonical_claim: str,
    domain: str = "cc-receipt-v1",
    salt_hex: str | None = None,
) -> CommitmentOpening:
    """Create a salted SHA-256 hiding commitment over a canonical claim."""
    claim_bytes = _claim_bytes(canonical_claim)
    if salt_hex is None:
        salt_hex = secrets.token_hex(32)
    elif not isinstance(salt_hex, str) or not salt_hex.strip():
        raise ReceiptVaultError("salt_hex must be a non-blank string")
    return CommitmentOpening(
        domain=domain,
        salt_hex=salt_hex,
        commitment_hex=_commitment_hex(domain, salt_hex, canonical_claim),
        claim_digest_hex=hashlib.sha256(claim_bytes).hexdigest(),
    )


def verify_hiding_commitment(opening: CommitmentOpening, canonical_claim: str) -> bool:
    """Constant-time check that the opening commits to the given claim."""
    if not isinstance(opening, CommitmentOpening):
        raise ReceiptVaultError("opening must be a CommitmentOpening")
    expected = _commitment_hex(opening.domain, opening.salt_hex, canonical_claim)
    return hmac.compare_digest(expected, opening.commitment_hex)


class ReceiptStore:
    """SQLite-backed store for scoped receipts and signed refusals."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(db_path)
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS scoped_receipts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                domain TEXT NOT NULL,
                salt_hex TEXT NOT NULL,
                commitment_hex TEXT NOT NULL,
                claim_digest_hex TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS signed_refusals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                refusal_digest_hex TEXT NOT NULL,
                signature_hex TEXT NOT NULL,
                signer_public_key_hex TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS scoped_receipt_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                doc_id TEXT NOT NULL,
                audience TEXT NOT NULL,
                role TEXT NOT NULL,
                commitment_hex TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                mac_hex TEXT NOT NULL,
                hmac_key_hex TEXT NOT NULL,
                expires_at_utc TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS signed_refusal_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id TEXT NOT NULL,
                audience TEXT NOT NULL,
                outcome TEXT NOT NULL,
                reason_code TEXT NOT NULL,
                commitment_hex TEXT NOT NULL,
                mac_hex TEXT NOT NULL,
                hmac_key_hex TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def record_scoped_receipt(
        self,
        session_id: str,
        doc_id: str,
        audience: str,
        role: str,
        commitment_hex: str,
        payload_json: str,
        hmac_key: str,
        expires_at_utc: str,
    ) -> dict:
        """Store a scoped receipt with an HMAC over its canonical fields."""
        if role not in ("holder", "verifier"):
            raise ReceiptVaultError("role must be 'holder' or 'verifier'")
        key_bytes = _hmac_key_bytes(hmac_key)
        for name, value in (
            ("session_id", session_id),
            ("doc_id", doc_id),
            ("audience", audience),
            ("commitment_hex", commitment_hex),
            ("payload_json", payload_json),
            ("expires_at_utc", expires_at_utc),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ReceiptVaultError(f"{name} must be a non-blank string")
        try:
            json.loads(payload_json)
        except (TypeError, ValueError) as exc:
            raise ReceiptVaultError("payload_json must be valid JSON") from exc
        mac_hex = hmac.new(
            key_bytes,
            f"{session_id}|{doc_id}|{audience}|{role}|{commitment_hex}|{payload_json}|{expires_at_utc}".encode(
                "utf-8"
            ),
            hashlib.sha256,
        ).hexdigest()
        cur = self._conn.execute(
            """
            INSERT INTO scoped_receipt_records (
                session_id, doc_id, audience, role, commitment_hex,
                payload_json, mac_hex, hmac_key_hex, expires_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                doc_id,
                audience,
                role,
                commitment_hex,
                payload_json,
                mac_hex,
                key_bytes.hex(),
                expires_at_utc,
            ),
        )
        self._conn.commit()
        return {
            "receipt_id": cur.lastrowid,
            "session_id": session_id,
            "doc_id": doc_id,
            "audience": audience,
            "role": role,
            "commitment_hex": commitment_hex,
            "payload_json": payload_json,
            "mac_hex": mac_hex,
            "expires_at_utc": expires_at_utc,
        }

    def verify_scoped_receipt(self, receipt_id: int, hmac_key: str) -> bool:
        """Constant-time check that a stored receipt matches the given HMAC key."""
        try:
            key_bytes = _hmac_key_bytes(hmac_key)
        except ReceiptVaultError:
            return False
        row = self._conn.execute(
            """
            SELECT session_id, doc_id, audience, role, commitment_hex,
                   payload_json, mac_hex, expires_at_utc
            FROM scoped_receipt_records WHERE id = ?
            """,
            (receipt_id,),
        ).fetchone()
        if row is None:
            return False
        session_id, doc_id, audience, role, commitment_hex, payload_json, mac_hex, expires_at_utc = row
        expected = hmac.new(
            key_bytes,
            f"{session_id}|{doc_id}|{audience}|{role}|{commitment_hex}|{payload_json}|{expires_at_utc}".encode(
                "utf-8"
            ),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected, mac_hex)

    def record_refusal(
        self,
        request_id: str,
        audience: str,
        outcome: str,
        reason_code: str,
        commitment_hex: str,
        hmac_key: str,
    ) -> dict:
        """Store a signed refusal with an HMAC over its canonical fields."""
        if outcome not in ("declined", "not_verified", "revoked"):
            raise ReceiptVaultError("outcome must be 'declined', 'not_verified', or 'revoked'")
        key_bytes = _hmac_key_bytes(hmac_key)
        for name, value in (
            ("request_id", request_id),
            ("audience", audience),
            ("reason_code", reason_code),
            ("commitment_hex", commitment_hex),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ReceiptVaultError(f"{name} must be a non-blank string")
        mac_hex = hmac.new(
            key_bytes,
            f"{request_id}|{audience}|{outcome}|{reason_code}|{commitment_hex}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        cur = self._conn.execute(
            """
            INSERT INTO signed_refusal_records (
                request_id, audience, outcome, reason_code,
                commitment_hex, mac_hex, hmac_key_hex
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request_id,
                audience,
                outcome,
                reason_code,
                commitment_hex,
                mac_hex,
                key_bytes.hex(),
            ),
        )
        self._conn.commit()
        return {
            "refusal_id": cur.lastrowid,
            "request_id": request_id,
            "audience": audience,
            "outcome": outcome,
            "reason_code": reason_code,
            "commitment_hex": commitment_hex,
            "mac_hex": mac_hex,
        }