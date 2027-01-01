"""BRC-42/43 key derivation and idempotent retry registry (stdlib only)."""

from __future__ import annotations

import hashlib
import hmac
import os
import sqlite3
from dataclasses import dataclass


class KeyDerivationError(ValueError):
    """Raised for invalid derivation inputs (empty secret or blank fields)."""


class KeyConflictError(RuntimeError):
    """Raised when a retry id collides with a different payload digest."""


def _require_non_blank(value, name: str) -> str:
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            value = value.hex()
    if not isinstance(value, str) or not value.strip():
        raise KeyDerivationError(f"{name} must be a non-blank string")
    return value


def derive_brc42_43_key(
    root_secret: str,
    counterparty_pub_hex: str,
    protocol_id: str,
    key_id: str,
    invoice_number: str,
) -> DerivedKeySpec:
    """Derive a BRC-42/43-style key binding protocol, key_id, invoice, and counterparty."""
    secret = _require_non_blank(root_secret, "root_secret")
    counterparty_pub_hex = _require_non_blank(counterparty_pub_hex, "counterparty_pub_hex")
    protocol_id = _require_non_blank(protocol_id, "protocol_id")
    key_id = _require_non_blank(key_id, "key_id")
    invoice_number = _require_non_blank(invoice_number, "invoice_number")
    binding = "|".join(
        (
            "brc42-43-v1",
            protocol_id,
            key_id,
            invoice_number,
            counterparty_pub_hex,
        )
    ).encode("utf-8")
    derived_hex = hmac.new(secret.encode("utf-8"), binding, hashlib.sha256).hexdigest()
    registry_key = hashlib.sha256(
        f"registry|{protocol_id}|{key_id}|{invoice_number}".encode("utf-8")
    ).hexdigest()
    return DerivedKeySpec(
        invoice_number=invoice_number,
        protocol_id=protocol_id,
        key_id=key_id,
        derived_hex=derived_hex,
        registry_key=registry_key,
    )


@dataclass(frozen=True)
class DerivedKeySpec:
    invoice_number: str
    protocol_id: str
    key_id: str
    derived_hex: str
    registry_key: str


class RetryRegistry:
    """SQLite-backed idempotency registry keyed by (request_id, audience, event_kind)."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(db_path)
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS idempotent_events (
                request_id TEXT NOT NULL,
                audience TEXT NOT NULL,
                event_kind TEXT NOT NULL,
                payload_digest_hex TEXT NOT NULL,
                tx_ref TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (request_id, audience, event_kind)
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def claim_or_replay(
        self,
        request_id: str,
        audience: str,
        event_kind: str,
        payload_digest_hex: str,
        tx_ref: str,
    ) -> tuple[bool, str]:
        """Claim an idempotency slot; replay on exact match, conflict on digest mismatch."""
        for name, value in (
            ("request_id", request_id),
            ("audience", audience),
            ("event_kind", event_kind),
            ("payload_digest_hex", payload_digest_hex),
            ("tx_ref", tx_ref),
        ):
            if not isinstance(value, str) or not value.strip():
                raise KeyDerivationError(f"{name} must be a non-blank string")
        try:
            self._conn.execute(
                """
                INSERT INTO idempotent_events (
                    request_id, audience, event_kind, payload_digest_hex, tx_ref
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (request_id, audience, event_kind, payload_digest_hex, tx_ref),
            )
            self._conn.commit()
            return True, tx_ref
        except sqlite3.IntegrityError:
            row = self._conn.execute(
                """
                SELECT payload_digest_hex, tx_ref
                FROM idempotent_events
                WHERE request_id = ? AND audience = ? AND event_kind = ?
                """,
                (request_id, audience, event_kind),
            ).fetchone()
            if row is None:
                raise
            existing_digest, existing_tx_ref = row
            if not hmac.compare_digest(existing_digest, payload_digest_hex):
                raise KeyConflictError(
                    "idempotency key already claimed with a different payload digest"
                ) from None
            return False, existing_tx_ref