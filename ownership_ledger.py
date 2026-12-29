"""
ownership_ledger.py — cryptographic ownership ledger for ContextCut PRO.

Append-only, hash-chained ownership transactions (Ed25519 signatures) backed
by SQLite.  Modeled on the INTEGYRS-style Ownership Layer: every MINT /
FREEZE / TRANSFER is a signed transaction chained to its predecessor via
``prev_tx_hash``, giving a tamper-evident history per document.

Env vars:
    CC_LEDGER_DB   SQLite ledger path (default /var/lib/contextcut/ownership_ledger.db)
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

_ACTIONS = ("MINT", "FREEZE", "TRANSFER")


def _db_path() -> Path:
    p = Path(os.environ.get("CC_LEDGER_DB", "/var/lib/contextcut/ownership_ledger.db"))
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return p


def _connect() -> sqlite3.Connection:
    con = sqlite3.connect(_db_path())
    con.execute(
        "CREATE TABLE IF NOT EXISTS ownership_tx("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "tx_hash TEXT NOT NULL, "
        "prev_tx_hash TEXT NOT NULL, "
        "doc_id TEXT NOT NULL, "
        "doc_sha256 TEXT NOT NULL, "
        "action TEXT NOT NULL, "
        "from_pubkey TEXT, "
        "to_pubkey TEXT, "
        "signature TEXT NOT NULL, "
        "ts_utc TEXT NOT NULL)"
    )
    return con


# --------------------------------------------------------------------------
# Anchoring (pluggable backend — BSV broadcaster can be dropped in later)
# --------------------------------------------------------------------------

class AnchorBackend:
    """Interface for external transaction anchoring (e.g. BSV testnet/mainnet)."""

    def anchor(self, tx_hash: str) -> str | None:
        """Broadcast/anchor ``tx_hash`` externally. Returns an external id or None."""
        raise NotImplementedError


class NoopAnchor(AnchorBackend):
    """Default backend: does nothing."""

    def anchor(self, tx_hash: str) -> str | None:
        return None


_anchor_backend: AnchorBackend = NoopAnchor()


def set_anchor_backend(backend: AnchorBackend) -> None:
    global _anchor_backend
    _anchor_backend = backend


# --------------------------------------------------------------------------
# Canonical payloads / signatures
# --------------------------------------------------------------------------

def canonical_json(payload: dict) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def build_sign_payload(doc_id: str, doc_sha256: str, action: str,
                       from_pubkey: str | None, to_pubkey: str | None,
                       prev_tx_hash: str) -> dict:
    """Deterministic payload that the owner signs (ts_utc excluded so the
    client can pre-compute the signature before the server timestamps it)."""
    return {
        "action": action,
        "doc_id": doc_id,
        "doc_sha256": doc_sha256,
        "from_pubkey": from_pubkey,
        "to_pubkey": to_pubkey,
        "prev_tx_hash": prev_tx_hash,
    }


def _pubkey_obj(pubkey_b64: str) -> Ed25519PublicKey:
    return Ed25519PublicKey.from_public_bytes(base64.b64decode(pubkey_b64))


def verify_signature(pubkey_b64: str, payload: dict, signature_b64: str) -> bool:
    try:
        _pubkey_obj(pubkey_b64).verify(
            base64.b64decode(signature_b64), canonical_json(payload).encode()
        )
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def _tx_hash(payload: dict, prev_tx_hash: str) -> str:
    return hashlib.sha256(
        (canonical_json(payload) + prev_tx_hash).encode()).hexdigest()


def _prev_tx_hash(con: sqlite3.Connection, doc_id: str) -> str:
    cur = con.execute(
        "SELECT tx_hash FROM ownership_tx WHERE doc_id = ? ORDER BY id DESC LIMIT 1",
        (doc_id,),
    )
    row = cur.fetchone()
    return row[0] if row else ""


def _insert_tx(con: sqlite3.Connection, payload: dict, prev_tx_hash: str,
               signature_b64: str) -> dict:
    tx_hash = _tx_hash(payload, prev_tx_hash)
    ts_utc = datetime.now(timezone.utc).isoformat()
    con.execute(
        "INSERT INTO ownership_tx(tx_hash, prev_tx_hash, doc_id, doc_sha256, "
        "action, from_pubkey, to_pubkey, signature, ts_utc) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (tx_hash, prev_tx_hash, payload["doc_id"], payload["doc_sha256"],
         payload["action"], payload["from_pubkey"], payload["to_pubkey"],
         signature_b64, ts_utc),
    )
    con.commit()
    return {"tx_hash": tx_hash, "prev_tx_hash": prev_tx_hash,
            "ts_utc": ts_utc, **payload}


# --------------------------------------------------------------------------
# State transitions
# --------------------------------------------------------------------------

def mint(doc_id: str, doc_sha256: str, owner_pubkey: str,
         signature_b64: str) -> dict:
    """MINT: allowed only if doc_id has no prior transactions."""
    con = _connect()
    try:
        if _prev_tx_hash(con, doc_id) != "":
            raise ValueError("doc already has ownership history (mint rejected)")
        payload = build_sign_payload(doc_id, doc_sha256, "MINT",
                                     owner_pubkey, None, "")
        if not verify_signature(owner_pubkey, payload, signature_b64):
            raise PermissionError("invalid signature")
        tx = _insert_tx(con, payload, "", signature_b64)
        _anchor_backend.anchor(tx["tx_hash"])
        return tx
    finally:
        con.close()


def freeze(doc_id: str, owner_pubkey: str, signature_b64: str) -> dict:
    """FREEZE: must be signed by the current owner."""
    con = _connect()
    try:
        state = get_asset_state(doc_id)
        if state is None:
            raise ValueError("no ownership record for doc")
        if state["owner_pubkey"] != owner_pubkey:
            raise PermissionError("not the current owner")
        prev = _prev_tx_hash(con, doc_id)
        payload = build_sign_payload(doc_id, state["doc_sha256"], "FREEZE",
                                     owner_pubkey, None, prev)
        if not verify_signature(owner_pubkey, payload, signature_b64):
            raise PermissionError("invalid signature")
        tx = _insert_tx(con, payload, prev, signature_b64)
        _anchor_backend.anchor(tx["tx_hash"])
        return tx
    finally:
        con.close()


def transfer(doc_id: str, from_pubkey: str, to_pubkey: str,
             signature_b64: str) -> dict:
    """TRANSFER: signed by the current owner; ownership moves to to_pubkey."""
    con = _connect()
    try:
        state = get_asset_state(doc_id)
        if state is None:
            raise ValueError("no ownership record for doc")
        if state["owner_pubkey"] != from_pubkey:
            raise PermissionError("not the current owner")
        prev = _prev_tx_hash(con, doc_id)
        payload = build_sign_payload(doc_id, state["doc_sha256"], "TRANSFER",
                                     from_pubkey, to_pubkey, prev)
        if not verify_signature(from_pubkey, payload, signature_b64):
            raise PermissionError("invalid signature")
        tx = _insert_tx(con, payload, prev, signature_b64)
        _anchor_backend.anchor(tx["tx_hash"])
        return tx
    finally:
        con.close()


# --------------------------------------------------------------------------
# Reads
# --------------------------------------------------------------------------

def _tx_rows(doc_id: str) -> list[dict]:
    con = _connect()
    try:
        cur = con.execute(
            "SELECT tx_hash, prev_tx_hash, doc_id, doc_sha256, action, "
            "from_pubkey, to_pubkey, signature, ts_utc "
            "FROM ownership_tx WHERE doc_id = ? ORDER BY id ASC",
            (doc_id,),
        )
        cols = ("tx_hash", "prev_tx_hash", "doc_id", "doc_sha256", "action",
                "from_pubkey", "to_pubkey", "signature", "ts_utc")
        return [dict(zip(cols, row)) for row in cur.fetchall()]
    finally:
        con.close()


def get_asset_state(doc_id: str) -> dict | None:
    """Return {owner_pubkey, status, doc_sha256, latest_tx_hash} or None."""
    rows = _tx_rows(doc_id)
    if not rows:
        return None
    owner = None
    status = "ACTIVE"
    doc_sha256 = ""
    for row in rows:
        if row["action"] == "MINT":
            owner = row["from_pubkey"]
            doc_sha256 = row["doc_sha256"]
            status = "ACTIVE"
        elif row["action"] == "FREEZE":
            status = "FROZEN"
        elif row["action"] == "TRANSFER":
            owner = row["to_pubkey"]
            status = "ACTIVE"
    return {
        "owner_pubkey": owner,
        "status": status,
        "doc_sha256": doc_sha256,
        "latest_tx_hash": rows[-1]["tx_hash"],
    }


def verify_chain(doc_id: str) -> bool:
    """Recompute every tx_hash and the prev_tx_hash linkage for doc_id."""
    rows = _tx_rows(doc_id)
    if not rows:
        return False
    prev = ""
    for row in rows:
        if row["prev_tx_hash"] != prev:
            return False
        payload = build_sign_payload(
            row["doc_id"], row["doc_sha256"], row["action"],
            row["from_pubkey"], row["to_pubkey"], row["prev_tx_hash"],
        )
        if _tx_hash(payload, row["prev_tx_hash"]) != row["tx_hash"]:
            return False
        if not verify_signature(row["from_pubkey"], payload, row["signature"]):
            return False
        prev = row["tx_hash"]
    return True