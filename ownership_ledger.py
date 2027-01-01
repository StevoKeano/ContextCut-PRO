"""
ownership_ledger.py — cryptographic ownership ledger for ContextCut PRO.

Append-only, hash-chained ownership transactions (Ed25519 signatures) backed
by SQLite.  Modeled on the KEANGAUSS-style Ownership Layer: every MINT /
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
import secrets
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

_ACTIONS = ("MINT", "FREEZE", "TRANSFER")
COMMIT_VERSION = "cc-commit-v1"
NODE_VERSION = "cc-node-v1"
ANCHOR_MODE_IMMEDIATE = "immediate"
ANCHOR_MODE_BATCH = "batch"
ANCHOR_BATCH_LEASE_SECONDS = 300
ANCHOR_BATCH_INTERVAL_SECONDS = 3600
ANCHOR_BATCH_MAX_RETRIES = 3


def _db_path() -> Path:
    p = Path(os.environ.get("CC_LEDGER_DB", "/var/lib/contextcut/ownership_ledger.db"))
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return p


def _anchor_mode() -> str:
    mode = os.environ.get("CC_ANCHOR_MODE", ANCHOR_MODE_IMMEDIATE).strip().lower()
    return ANCHOR_MODE_BATCH if mode == ANCHOR_MODE_BATCH else ANCHOR_MODE_IMMEDIATE


def _anchor_batch_size() -> int:
    try:
        size = int(os.environ.get("CC_ANCHOR_BATCH_SIZE", "16"))
    except ValueError:
        size = 16
    return max(1, size)


def _anchor_batch_interval() -> int:
    try:
        interval = int(os.environ.get("CC_ANCHOR_BATCH_INTERVAL_SECONDS",
                                      str(ANCHOR_BATCH_INTERVAL_SECONDS)))
    except ValueError:
        interval = ANCHOR_BATCH_INTERVAL_SECONDS
    return max(1, interval)


def _anchor_batch_lease() -> int:
    try:
        lease = int(os.environ.get("CC_ANCHOR_BATCH_LEASE_SECONDS",
                                   str(ANCHOR_BATCH_LEASE_SECONDS)))
    except ValueError:
        lease = ANCHOR_BATCH_LEASE_SECONDS
    return max(1, lease)


def _anchor_batch_max_retries() -> int:
    try:
        retries = int(os.environ.get("CC_ANCHOR_BATCH_MAX_RETRIES",
                                     str(ANCHOR_BATCH_MAX_RETRIES)))
    except ValueError:
        retries = ANCHOR_BATCH_MAX_RETRIES
    return max(0, retries)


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
    _migrate_anchor_columns(con)
    _migrate_commitment_columns(con)
    _migrate_batch_columns(con)
    _migrate_batch_tables(con)
    return con


def _migrate_batch_tables(con: sqlite3.Connection) -> None:
    """Additive Phase 2 batching tables: anchor_batch + anchor_batch_items."""
    con.execute(
        "CREATE TABLE IF NOT EXISTS anchor_batch("
        "batch_id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "merkle_root TEXT, "
        "anchor_txid TEXT, "
        "anchor_status TEXT NOT NULL DEFAULT 'PENDING', "
        "anchor_error TEXT, "
        "retry_count INTEGER NOT NULL DEFAULT 0, "
        "lease_expires_at REAL, "
        "created_at_utc TEXT NOT NULL, "
        "anchored_at_utc TEXT)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS anchor_batch_items("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "batch_id INTEGER NOT NULL, "
        "tx_hash TEXT NOT NULL, "
        "leaf_index INTEGER NOT NULL, "
        "leaf_hash TEXT NOT NULL, "
        "merkle_proof TEXT, "
        "UNIQUE(tx_hash))"
    )
    con.commit()


def _migrate_batch_columns(con: sqlite3.Connection) -> None:
    """Safely add nullable batch linkage columns if missing."""
    cur = con.execute("PRAGMA table_info(ownership_tx)")
    existing = {row[1] for row in cur.fetchall()}
    for col, decl in (("batch_id", "INTEGER"),
                      ("merkle_proof", "TEXT"),
                      ("retry_count", "INTEGER")):
        if col not in existing:
            con.execute(f"ALTER TABLE ownership_tx ADD COLUMN {col} {decl}")
    con.commit()


def _migrate_commitment_columns(con: sqlite3.Connection) -> None:
    """Safely add nullable commitment columns if missing."""
    cur = con.execute("PRAGMA table_info(ownership_tx)")
    existing = {row[1] for row in cur.fetchall()}
    for col, decl in (("salt", "TEXT"),
                      ("commitment_hash", "TEXT"),
                      ("commit_version", "TEXT")):
        if col not in existing:
            con.execute(f"ALTER TABLE ownership_tx ADD COLUMN {col} {decl}")
    con.commit()


def _migrate_anchor_columns(con: sqlite3.Connection) -> None:
    """Safely add nullable anchor metadata columns if missing."""
    cur = con.execute("PRAGMA table_info(ownership_tx)")
    existing = {row[1] for row in cur.fetchall()}
    for col, decl in (("anchor_txid", "TEXT"),
                      ("anchor_network", "TEXT"),
                      ("anchor_status", "TEXT"),
                      ("anchor_error", "TEXT"),
                      ("attestation_mode", "TEXT"),
                      ("actor_label", "TEXT"),
                      ("seal_digest", "TEXT")):
        if col not in existing:
            con.execute(f"ALTER TABLE ownership_tx ADD COLUMN {col} {decl}")
    con.commit()


def _record_anchor(tx_hash: str, anchor_txid: str | None,
                   anchor_status: str, anchor_error: str | None = None) -> None:
    con = _connect()
    try:
        con.execute(
            "UPDATE ownership_tx SET anchor_txid = ?, anchor_network = ?, "
            "anchor_status = ?, anchor_error = ? WHERE tx_hash = ?",
            (anchor_txid,
             "bsv_testnet" if anchor_txid else None,
             anchor_status, anchor_error, tx_hash),
        )
        con.commit()
    finally:
        con.close()


def _anchor_and_record(tx_hash: str, commitment_hash: str | None = None,
                       ) -> tuple[str | None, str | None]:
    """Run the configured anchor backend on the salted commitment hash;
    never let failures propagate. Returns (anchor_txid, anchor_status)."""
    backend = _resolve_anchor_backend()
    anchor_digest = commitment_hash or tx_hash
    if _anchor_mode() == ANCHOR_MODE_BATCH:
        # Batch mode: queue for Merkle-root batching (D3); the batch
        # anchorer claims and broadcasts later.
        _record_anchor(tx_hash, None, "NONE")
        return None, "NONE"
    if isinstance(backend, NoopAnchor):
        _record_anchor(tx_hash, None, "NONE")
        return None, "NONE"
    try:
        anchor_txid = backend.anchor(anchor_digest)
    except Exception as exc:  # backend raised despite internal handling
        _record_anchor(tx_hash, None, "FAILED", str(exc))
        return None, "FAILED"
    if anchor_txid:
        _record_anchor(tx_hash, anchor_txid, "ANCHORED")
        return anchor_txid, "ANCHORED"
    _record_anchor(tx_hash, None, "FAILED",
                   "broadcast failed (see anchor_error / network)")
    return None, "FAILED"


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


_anchor_backend: AnchorBackend | None = None


def set_anchor_backend(backend: AnchorBackend) -> None:
    global _anchor_backend
    _anchor_backend = backend


def _resolve_anchor_backend() -> AnchorBackend:
    """Return the explicitly-set backend, or build one from env config."""
    if _anchor_backend is not None:
        return _anchor_backend
    backend_name = os.environ.get("CC_ANCHOR_BACKEND", "noop")
    if backend_name == "bsv_testnet":
        import bsv_anchor
        return bsv_anchor.BsvTestnetAnchor()
    return NoopAnchor()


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


def new_salt() -> str:
    """Fresh 32-byte cryptographically random salt (hex)."""
    return secrets.token_bytes(32).hex()


def build_commitment(payload: dict, prev_tx_hash: str, ts_utc: str,
                     salt_hex: str) -> str:
    """Salted commitment hash: sha256 over a versioned, NUL-separated
    preimage binding the tx payload, chain link, timestamp, and random salt.
    Distinct from tx_hash so the on-chain OP_RETURN carries a value that
    changes with every mint even for identical logical transactions."""
    preimage = (COMMIT_VERSION.encode() + b"\x00" +
                canonical_json(payload).encode() + b"\x00" +
                prev_tx_hash.encode() + b"\x00" +
                ts_utc.encode() + b"\x00" +
                bytes.fromhex(salt_hex))
    return hashlib.sha256(preimage).hexdigest()


def _prev_tx_hash(con: sqlite3.Connection, doc_id: str) -> str:
    cur = con.execute(
        "SELECT tx_hash FROM ownership_tx WHERE doc_id = ? ORDER BY id DESC LIMIT 1",
        (doc_id,),
    )
    row = cur.fetchone()
    return row[0] if row else ""


def _insert_tx(con: sqlite3.Connection, payload: dict, prev_tx_hash: str,
               signature_b64: str, actor_label: str = "",
               attestation_mode: str = "tier1_ed25519") -> dict:
    if attestation_mode not in ("tier1_ed25519", "tier0_attested"):
        raise ValueError("attestation_mode must be 'tier1_ed25519' or 'tier0_attested'")
    tx_hash = _tx_hash(payload, prev_tx_hash)
    ts_utc = datetime.now(timezone.utc).isoformat()
    seal_digest = hashlib.sha256(
        (canonical_json(payload) + prev_tx_hash + ts_utc).encode()
    ).hexdigest()
    salt_hex = new_salt()
    commitment_hash = build_commitment(payload, prev_tx_hash, ts_utc, salt_hex)
    con.execute(
        "INSERT INTO ownership_tx(tx_hash, prev_tx_hash, doc_id, doc_sha256, "
        "action, from_pubkey, to_pubkey, signature, ts_utc, "
        "attestation_mode, actor_label, seal_digest, "
        "salt, commitment_hash, commit_version) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (tx_hash, prev_tx_hash, payload["doc_id"], payload["doc_sha256"],
         payload["action"], payload["from_pubkey"], payload["to_pubkey"],
         signature_b64, ts_utc, attestation_mode, actor_label, seal_digest,
         salt_hex, commitment_hash, COMMIT_VERSION),
    )
    con.commit()
    return {"tx_hash": tx_hash, "prev_tx_hash": prev_tx_hash,
            "ts_utc": ts_utc, "attestation_mode": attestation_mode,
            "actor_label": actor_label, "seal_digest": seal_digest,
            "salt": salt_hex, "commitment_hash": commitment_hash,
            "commit_version": COMMIT_VERSION,
            **payload}


# --------------------------------------------------------------------------
# State transitions
# --------------------------------------------------------------------------

def mint(doc_id: str, doc_sha256: str, owner_pubkey: str,
         signature_b64: str, actor_label: str = "",
         attestation_mode: str = "tier1_ed25519") -> dict:
    """MINT: allowed only if doc_id has no prior transactions."""
    con = _connect()
    try:
        if _prev_tx_hash(con, doc_id) != "":
            raise ValueError("doc already has ownership history (mint rejected)")
        payload = build_sign_payload(doc_id, doc_sha256, "MINT",
                                     owner_pubkey, None, "")
        if not verify_signature(owner_pubkey, payload, signature_b64):
            raise PermissionError("invalid signature")
        tx = _insert_tx(con, payload, "", signature_b64, actor_label, attestation_mode)
        anchor_txid, anchor_status = _anchor_and_record(
            tx["tx_hash"], tx["commitment_hash"])
        tx["anchor_txid"] = anchor_txid
        tx["anchor_status"] = anchor_status
        return tx
    finally:
        con.close()


def freeze(doc_id: str, owner_pubkey: str, signature_b64: str,
           actor_label: str = "", attestation_mode: str = "tier1_ed25519") -> dict:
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
        tx = _insert_tx(con, payload, prev, signature_b64, actor_label, attestation_mode)
        anchor_txid, anchor_status = _anchor_and_record(
            tx["tx_hash"], tx["commitment_hash"])
        tx["anchor_txid"] = anchor_txid
        tx["anchor_status"] = anchor_status
        return tx
    finally:
        con.close()


def transfer(doc_id: str, from_pubkey: str, to_pubkey: str,
             signature_b64: str, actor_label: str = "",
             attestation_mode: str = "tier1_ed25519") -> dict:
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
        tx = _insert_tx(con, payload, prev, signature_b64, actor_label, attestation_mode)
        anchor_txid, anchor_status = _anchor_and_record(
            tx["tx_hash"], tx["commitment_hash"])
        tx["anchor_txid"] = anchor_txid
        tx["anchor_status"] = anchor_status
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
            "SELECT t.tx_hash, t.prev_tx_hash, t.doc_id, t.doc_sha256, "
            "t.action, t.from_pubkey, t.to_pubkey, t.signature, t.ts_utc, "
            "t.anchor_txid, t.anchor_network, t.anchor_status, t.anchor_error, "
            "t.attestation_mode, t.actor_label, t.seal_digest, "
            "t.salt, t.commitment_hash, t.commit_version, "
            "COALESCE(t.batch_id, i.batch_id) AS batch_id, "
            "COALESCE(t.merkle_proof, i.merkle_proof) AS merkle_proof, "
            "COALESCE(t.retry_count, b.retry_count, 0) AS retry_count "
            "FROM ownership_tx t "
            "LEFT JOIN anchor_batch_items i ON i.tx_hash = t.tx_hash "
            "LEFT JOIN anchor_batch b ON b.batch_id = i.batch_id "
            "WHERE t.doc_id = ? ORDER BY t.id ASC",
            (doc_id,),
        )
        cols = ("tx_hash", "prev_tx_hash", "doc_id", "doc_sha256", "action",
                "from_pubkey", "to_pubkey", "signature", "ts_utc",
                "anchor_txid", "anchor_network", "anchor_status", "anchor_error",
                "attestation_mode", "actor_label", "seal_digest",
                "salt", "commitment_hash", "commit_version",
                "batch_id", "merkle_proof", "retry_count")
        return [dict(zip(cols, row)) for row in cur.fetchall()]
    finally:
        con.close()


def get_tx(doc_id: str, tx_hash: str) -> dict | None:
    """Return a single ledger row by tx_hash (includes salt/commitment)."""
    for row in _tx_rows(doc_id):
        if row["tx_hash"] == tx_hash:
            return row
    return None


def get_asset_state(doc_id: str) -> dict | None:
    """Return {owner_pubkey, status, doc_sha256, latest_tx_hash, ...} or None."""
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
    latest = rows[-1]
    return {
        "owner_pubkey": owner,
        "status": status,
        "doc_sha256": doc_sha256,
        "latest_tx_hash": latest["tx_hash"],
        "anchor_txid": latest["anchor_txid"],
        "anchor_network": latest["anchor_network"],
        "anchor_status": latest["anchor_status"] or "NONE",
        "attestation_mode": latest["attestation_mode"] or "tier1_ed25519",
        "actor_label": latest["actor_label"] or "",
        "seal_digest": latest["seal_digest"] or "",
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
        salt_hex = row.get("salt")
        if salt_hex:
            if row.get("commit_version") != COMMIT_VERSION:
                return False
            try:
                if len(bytes.fromhex(salt_hex)) != 32:
                    return False
            except ValueError:
                return False
            expected_commitment = build_commitment(
                payload, row["prev_tx_hash"], row["ts_utc"], salt_hex)
            if row.get("commitment_hash") != expected_commitment:
                return False
        prev = row["tx_hash"]
    return True


# --------------------------------------------------------------------------
# CLI: --verify-anchor <doc_id>
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# Phase 2: Merkle-root batching (D1–D5 locked decisions)
# --------------------------------------------------------------------------

def _leaf_hash(tx_hash: str) -> bytes:
    """cc-node-v1 leaf: sha256(cc-node-v1 \\x00 <raw 32-byte tx hash>)."""
    return hashlib.sha256(NODE_VERSION.encode() + b"\x00" +
                          bytes.fromhex(tx_hash)).digest()


def _node_hash(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(left + right).digest()


def merkle_root(leaf_hashes: list[bytes]) -> bytes:
    """Deterministic Merkle root with duplicate-last-leaf padding (D2)."""
    if not leaf_hashes:
        raise ValueError("merkle_root requires at least one leaf")
    level = list(leaf_hashes)
    while len(level) > 1:
        if len(level) % 2 == 1:
            level.append(level[-1])  # duplicate-last-leaf
        level = [_node_hash(level[i], level[i + 1])
                 for i in range(0, len(level), 2)]
    return level[0]


def merkle_root_hex(tx_hashes: list[str]) -> str:
    return merkle_root([_leaf_hash(h) for h in tx_hashes]).hex()


def merkle_proof(tx_hashes: list[str], index: int) -> list[dict]:
    """Inclusion proof for ``tx_hashes[index]``: ordered
    {"pos": "L"|"R", "hash": hex} siblings (D2)."""
    if not 0 <= index < len(tx_hashes):
        raise IndexError("leaf index out of range")
    level = [_leaf_hash(h) for h in tx_hashes]
    proof: list[dict] = []
    idx = index
    while len(level) > 1:
        if len(level) % 2 == 1:
            level.append(level[-1])
        if idx % 2 == 0:
            sibling = level[idx + 1]
            pos = "R"
        else:
            sibling = level[idx - 1]
            pos = "L"
        proof.append({"pos": pos, "hash": sibling.hex()})
        idx //= 2
        level = [_node_hash(level[i], level[i + 1])
                 for i in range(0, len(level), 2)]
    return proof


def verify_batch_inclusion(tx_hash: str, merkle_proof: list[dict],
                           merkle_root_hex: str) -> bool:
    """Recompute the Merkle root from a leaf + inclusion proof (D2)."""
    try:
        node = _leaf_hash(tx_hash)
        root = bytes.fromhex(merkle_root_hex)
        for step in merkle_proof:
            sibling = bytes.fromhex(step["hash"])
            if step["pos"] == "L":
                node = _node_hash(sibling, node)
            elif step["pos"] == "R":
                node = _node_hash(node, sibling)
            else:
                return False
        return node == root
    except (ValueError, TypeError, KeyError):
        return False


def _now() -> float:
    import time
    return time.time()


def claim_anchor_batch() -> list[dict]:
    """Atomically claim up to CC_ANCHOR_BATCH_SIZE unanchored txs into a new
    batch (D3). Reclaims txs whose previous batch lease expired or exhausted
    retries. Returns the claimed rows (oldest first) or [] when nothing is
    due (batch mode also honors the CC_ANCHOR_BATCH_INTERVAL_SECONDS gate)."""
    if _anchor_mode() != ANCHOR_MODE_BATCH:
        return []
    size = _anchor_batch_size()
    lease = _anchor_batch_lease()
    now = _now()
    con = _connect()
    try:
        # Reclaim first: drop items from prior failed batches whose lease
        # expired and that still have retries left; exhausted items stay
        # FAILED and are never reclaimed.
        max_retries = _anchor_batch_max_retries()
        cur = con.execute(
            "SELECT b.batch_id, b.retry_count FROM anchor_batch b "
            "JOIN anchor_batch_items i ON i.batch_id = b.batch_id "
            "WHERE b.anchor_status = 'FAILED' "
            "AND (b.lease_expires_at IS NULL OR b.lease_expires_at <= ?) "
            "GROUP BY b.batch_id HAVING MAX(b.retry_count) < ?",
            (_now(), max_retries),
        )
        reclaimable = {batch_id for batch_id, retries in cur.fetchall()
                       if retries < max_retries}
        if reclaimable:
            placeholders = ",".join("?" * len(reclaimable))
            con.execute(
                f"DELETE FROM anchor_batch_items WHERE batch_id IN "
                f"({placeholders})",
                tuple(reclaimable),
            )
            con.execute(
                f"UPDATE ownership_tx SET batch_id = NULL, "
                f"anchor_status = NULL WHERE batch_id IN ({placeholders})",
                tuple(reclaimable),
            )
            con.execute(
                f"DELETE FROM anchor_batch WHERE batch_id IN ({placeholders})",
                tuple(reclaimable),
            )
        # Select candidates: never batched, or reclaimed from a failed batch.
        # Txs already in a PENDING/ANCHORED batch are excluded.
        cur = con.execute(
            "SELECT t.tx_hash FROM ownership_tx t "
            "LEFT JOIN anchor_batch b ON b.batch_id = t.batch_id "
            "WHERE (t.anchor_status IS NULL OR t.anchor_status = 'NONE') "
            "AND (t.batch_id IS NULL OR b.batch_id IS NULL) "
            "ORDER BY t.id ASC LIMIT ?",
            (size,),
        )
        candidates = [row[0] for row in cur.fetchall()]
        if not candidates:
            return []
        if not _batch_interval_due(con):
            return []
        cur = con.execute(
            "INSERT INTO anchor_batch(anchor_status, created_at_utc, "
            "lease_expires_at) VALUES ('PENDING', ?, ?)",
            (datetime.now(timezone.utc).isoformat(), now + lease),
        )
        batch_id = cur.lastrowid
        claimed: list[dict] = []
        for i, tx_hash in enumerate(candidates):
            leaf = _leaf_hash(tx_hash)
            con.execute(
                "INSERT OR IGNORE INTO anchor_batch_items(batch_id, tx_hash, "
                "leaf_index, leaf_hash) VALUES (?, ?, ?, ?)",
                (batch_id, tx_hash, i, leaf.hex()),
            )
            con.execute(
                "UPDATE ownership_tx SET batch_id = ?, "
                "retry_count = COALESCE(retry_count, 0) + 0 "
                "WHERE tx_hash = ?",
                (batch_id, tx_hash),
            )
            claimed.append({"tx_hash": tx_hash, "leaf_index": i,
                           "leaf_hash": leaf.hex()})
        con.commit()
        # Attach proofs now that the full leaf set is fixed.
        tx_hashes = [item["tx_hash"] for item in claimed]
        for item in claimed:
            proof = merkle_proof(tx_hashes, item["leaf_index"])
            con.execute(
                "UPDATE anchor_batch_items SET merkle_proof = ? "
                "WHERE batch_id = ? AND tx_hash = ?",
                (canonical_json(proof), batch_id, item["tx_hash"]),
            )
        con.commit()
        return claimed
    finally:
        con.close()


def _batch_interval_due(con: sqlite3.Connection) -> bool:
    """True when the last anchored batch is older than the configured
    interval (D5: 3600s default) or no batch exists yet."""
    cur = con.execute(
        "SELECT anchored_at_utc FROM anchor_batch "
        "WHERE anchor_status = 'ANCHORED' ORDER BY batch_id DESC LIMIT 1")
    row = cur.fetchone()
    if row is None or not row[0]:
        return True
    try:
        last = datetime.fromisoformat(row[0]).timestamp()
    except ValueError:
        return True
    return (_now() - last) >= _anchor_batch_interval()


def finalize_batch(batch_id: int, anchor_txid: str | None,
                   anchor_status: str, anchor_error: str | None = None,
                   merkle_root: str | None = None) -> None:
    """Record the outcome of a batch anchor attempt (D5: retry_count up to
    max_retries; on exhaustion the items stay FAILED and are not reclaimed)."""
    con = _connect()
    try:
        if anchor_status == "ANCHORED":
            con.execute(
                "UPDATE anchor_batch SET anchor_txid = ?, anchor_status = ?, "
                "anchor_error = NULL, anchored_at_utc = ?, lease_expires_at = NULL, "
                "merkle_root = COALESCE(?, merkle_root) "
                "WHERE batch_id = ?",
                (anchor_txid, anchor_status,
                 datetime.now(timezone.utc).isoformat(), merkle_root, batch_id),
            )
            con.execute(
                "UPDATE ownership_tx SET anchor_txid = ?, anchor_network = ?, "
                "anchor_status = 'ANCHORED', anchor_error = NULL "
                "WHERE batch_id = ?",
                (anchor_txid, "bsv_testnet", batch_id),
            )
        else:
            con.execute(
                "UPDATE anchor_batch SET anchor_status = 'FAILED', "
                "anchor_error = ?, retry_count = retry_count + 1, "
                "lease_expires_at = NULL WHERE batch_id = ?",
                (anchor_error, batch_id),
            )
            con.execute(
                "UPDATE ownership_tx SET anchor_status = 'FAILED', "
                "anchor_error = ? WHERE batch_id = ?",
                (anchor_error, batch_id),
            )
        con.commit()
    finally:
        con.close()


def get_batch_proof(tx_hash: str) -> dict | None:
    """Return {"batch_id", "merkle_root", "merkle_proof", "anchor_txid",
    "anchor_status"} for a batched tx, or None."""
    con = _connect()
    try:
        cur = con.execute(
            "SELECT b.batch_id, b.anchor_txid, b.anchor_status, "
            "i.merkle_proof, "
            "(SELECT GROUP_CONCAT(t.tx_hash, ',') FROM ("
            "  SELECT tx_hash FROM anchor_batch_items "
            "  WHERE batch_id = b.batch_id ORDER BY leaf_index"
            ") t2 JOIN ownership_tx t ON t.tx_hash = t2.tx_hash) AS tx_hashes "
            "FROM anchor_batch_items i JOIN anchor_batch b "
            "ON b.batch_id = i.batch_id WHERE i.tx_hash = ?",
            (tx_hash,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        batch_id, anchor_txid, anchor_status, proof_json, tx_hashes_csv = row
        if not tx_hashes_csv:
            return None
        tx_hashes = tx_hashes_csv.split(",")
        root = merkle_root_hex(tx_hashes)
        return {
            "batch_id": batch_id,
            "merkle_root": root,
            "merkle_proof": json.loads(proof_json) if proof_json else [],
            "anchor_txid": anchor_txid,
            "anchor_status": anchor_status,
        }
    finally:
        con.close()


def _cli_verify_anchor(doc_id: str) -> int:
    rows = _tx_rows(doc_id)
    if not rows:
        print(f"no ownership record for {doc_id}")
        return 1
    import bsv_anchor
    backend = bsv_anchor.BsvTestnetAnchor()
    ok_any = False
    for row in rows:
        txid = row["anchor_txid"]
        if not txid:
            print(f"{row['tx_hash'][:16]}…  anchor_status={row['anchor_status']}")
            continue
        confirmed = backend.verify_anchor(txid)
        ok_any = ok_any or confirmed
        status = "CONFIRMED" if confirmed else "UNCONFIRMED"
        print(f"{row['tx_hash'][:16]}…  anchor_txid={txid}  {status}")
    return 0 if ok_any else 1


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="ownership ledger CLI")
    parser.add_argument("--verify-anchor", metavar="DOC_ID",
                        help="check WhatsOnChain for the doc's anchor tx")
    args = parser.parse_args(argv)
    if args.verify_anchor:
        return _cli_verify_anchor(args.verify_anchor)
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())