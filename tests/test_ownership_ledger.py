"""Tests for ownership_ledger.py — Ed25519 hash-chained ownership layer."""

import base64
import os
import sqlite3

import fitz
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

import ownership_ledger
import tile_gate

DOC_ID = "sample.pdf"


def _keypair():
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()
    pub_b64 = base64.b64encode(pub.public_bytes_raw()).decode()
    return priv, pub_b64


def _sign(priv: Ed25519PrivateKey, doc_id: str, doc_sha256: str, action: str,
          from_pubkey: str | None, to_pubkey: str | None,
          prev_tx_hash: str = "") -> str:
    payload = ownership_ledger.build_sign_payload(
        doc_id, doc_sha256, action, from_pubkey, to_pubkey, prev_tx_hash)
    sig = priv.sign(ownership_ledger.canonical_json(payload).encode())
    return base64.b64encode(sig).decode()


@pytest.fixture()
def vault(tmp_path, monkeypatch):
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    monkeypatch.setenv("CC_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("CC_AUDIT_DB", str(tmp_path / "audit.db"))
    monkeypatch.setenv("CC_LEDGER_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("CC_LEASE_SECRET", "test-secret")
    tile_gate._REVOKED_SIDS.clear()

    doc = fitz.open()
    for _ in range(2):
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 100), "ContextCut ownership test page", fontsize=14)
    doc.save(vault_dir / DOC_ID)
    doc.close()
    return vault_dir


@pytest.fixture()
def client(vault):
    return TestClient(tile_gate.app)


def _mint(client, priv, pub_b64, doc_sha256):
    sig = _sign(priv, DOC_ID, doc_sha256, "MINT", pub_b64, None)
    return client.post("/api/vault/ownership/mint", json={
        "doc_id": DOC_ID, "doc_sha256": doc_sha256,
        "owner_pubkey": pub_b64, "signature": sig,
    })


def _freeze(client, priv, pub_b64, doc_sha256):
    prev = client.get(f"/api/vault/ownership/{DOC_ID}").json()["latest_tx_hash"]
    sig = _sign(priv, DOC_ID, doc_sha256, "FREEZE", pub_b64, None, prev)
    return client.post("/api/vault/ownership/freeze", json={
        "doc_id": DOC_ID, "owner_pubkey": pub_b64, "signature": sig,
    })


def _transfer(client, priv, from_pub, to_pub, doc_sha256):
    prev = client.get(f"/api/vault/ownership/{DOC_ID}").json()["latest_tx_hash"]
    sig = _sign(priv, DOC_ID, doc_sha256, "TRANSFER", from_pub, to_pub, prev)
    return client.post("/api/vault/ownership/transfer", json={
        "doc_id": DOC_ID, "from_pubkey": from_pub,
        "to_pubkey": to_pub, "signature": sig,
    })


def _lease(client, user_id):
    return client.post("/api/vault/lease",
                       json={"user_id": user_id, "doc_id": DOC_ID})


def _tile(client, token):
    return client.get(f"/api/vault/tile/{DOC_ID}/0",
                      headers={"Authorization": f"Bearer {token}"})


def _doc_sha256(vault_dir) -> str:
    import hashlib
    return hashlib.sha256((vault_dir / DOC_ID).read_bytes()).hexdigest()


def test_mint_lease_tile_flow(client, vault):
    priv, pub = _keypair()
    sha = _doc_sha256(vault)

    r = _mint(client, priv, pub, sha)
    assert r.status_code == 200
    assert r.json()["tx"]["action"] == "MINT"

    state = client.get(f"/api/vault/ownership/{DOC_ID}").json()
    assert state["owner_pubkey"] == pub
    assert state["status"] == "ACTIVE"
    assert state["chain_valid"] is True

    lease = _lease(client, pub)
    assert lease.status_code == 200

    r = _tile(client, lease.json()["lease_token"])
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"


def test_freeze_blocks_lease_and_tile(client, vault):
    priv, pub = _keypair()
    sha = _doc_sha256(vault)
    assert _mint(client, priv, pub, sha).status_code == 200

    lease = _lease(client, pub)
    assert lease.status_code == 200
    token = lease.json()["lease_token"]

    r = _freeze(client, priv, pub, sha)
    assert r.status_code == 200

    assert client.get(f"/api/vault/ownership/{DOC_ID}").json()["status"] == "FROZEN"

    assert _tile(client, token).status_code == 403
    r = client.post("/api/vault/lease/renew",
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403
    assert r.json()["error"] == "ownership frozen or transferred"

    assert _lease(client, pub).status_code == 403


def test_transfer_moves_ownership(client, vault):
    priv_a, pub_a = _keypair()
    priv_b, pub_b = _keypair()
    sha = _doc_sha256(vault)
    assert _mint(client, priv_a, pub_a, sha).status_code == 200

    lease_a = _lease(client, pub_a)
    assert lease_a.status_code == 200
    token_a = lease_a.json()["lease_token"]

    r = _transfer(client, priv_a, pub_a, pub_b, sha)
    assert r.status_code == 200

    state = client.get(f"/api/vault/ownership/{DOC_ID}").json()
    assert state["owner_pubkey"] == pub_b
    assert state["status"] == "ACTIVE"
    assert state["chain_valid"] is True

    # old owner rejected
    assert _tile(client, token_a).status_code == 403
    assert _lease(client, pub_a).status_code == 403

    # new owner succeeds
    lease_b = _lease(client, pub_b)
    assert lease_b.status_code == 200
    assert _tile(client, lease_b.json()["lease_token"]).status_code == 200


def test_tampered_row_breaks_chain(client, vault):
    import os
    priv, pub = _keypair()
    sha = _doc_sha256(vault)
    assert _mint(client, priv, pub, sha).status_code == 200
    assert ownership_ledger.verify_chain(DOC_ID) is True

    con = sqlite3.connect(os.environ["CC_LEDGER_DB"])
    try:
        con.execute("UPDATE ownership_tx SET doc_sha256 = ? WHERE doc_id = ?",
                    ("0" * 64, DOC_ID))
        con.commit()
    finally:
        con.close()

    assert ownership_ledger.verify_chain(DOC_ID) is False


def test_mint_rejected_twice(client, vault):
    priv, pub = _keypair()
    sha = _doc_sha256(vault)
    assert _mint(client, priv, pub, sha).status_code == 200
    assert _mint(client, priv, pub, sha).status_code == 400


def test_invalid_signature_rejected(client, vault):
    priv, pub = _keypair()
    sha = _doc_sha256(vault)
    r = client.post("/api/vault/ownership/mint", json={
        "doc_id": DOC_ID, "doc_sha256": sha,
        "owner_pubkey": pub, "signature": base64.b64encode(b"junk").decode(),
    })
    assert r.status_code == 403


def test_freeze_by_non_owner_rejected(client, vault):
    priv_a, pub_a = _keypair()
    priv_b, pub_b = _keypair()
    sha = _doc_sha256(vault)
    assert _mint(client, priv_a, pub_a, sha).status_code == 200
    assert _freeze(client, priv_b, pub_b, sha).status_code == 403


def test_noop_anchor_backend():
    backend = ownership_ledger.NoopAnchor()
    assert backend.anchor("deadbeef") is None


# ---------------------------------------------------------------------------
# Salted commitment hashes (cc-commit-v1)
# ---------------------------------------------------------------------------

def test_mint_returns_salted_commitment(client, vault):
    priv, pub = _keypair()
    sha = _doc_sha256(vault)
    r = _mint(client, priv, pub, sha)
    assert r.status_code == 200
    tx = r.json()["tx"]
    assert len(tx["salt"]) == 64
    bytes.fromhex(tx["salt"])  # valid hex
    assert len(tx["commitment_hash"]) == 64
    assert tx["commit_version"] == "cc-commit-v1"
    assert tx["commitment_hash"] != tx["tx_hash"]
    # legacy fields unchanged in shape
    assert len(tx["tx_hash"]) == 64
    assert len(tx["seal_digest"]) == 64


def test_salt_is_unique_per_transaction(client, vault):
    priv, pub = _keypair()
    sha = _doc_sha256(vault)
    assert _mint(client, priv, pub, sha).status_code == 200
    assert _freeze(client, priv, pub, sha).status_code == 200
    salts = set()
    con = sqlite3.connect(os.environ["CC_LEDGER_DB"])
    try:
        for (salt,) in con.execute(
                "SELECT salt FROM ownership_tx WHERE doc_id = ?", (DOC_ID,)):
            salts.add(salt)
    finally:
        con.close()
    assert len(salts) == 2  # random salt makes each commitment unique


def test_commitment_deterministic_for_fixed_inputs():
    payload = ownership_ledger.build_sign_payload(
        DOC_ID, "ab" * 32, "MINT", "pub", None, "")
    c1 = ownership_ledger.build_commitment(payload, "", "2026-01-01T00:00:00+00:00",
                                           "cd" * 32)
    c2 = ownership_ledger.build_commitment(payload, "", "2026-01-01T00:00:00+00:00",
                                           "cd" * 32)
    assert c1 == c2
    # different salt -> different commitment
    assert c1 != ownership_ledger.build_commitment(
        payload, "", "2026-01-01T00:00:00+00:00", "ef" * 32)


def test_legacy_rows_without_salt_still_verify_chain(client, vault):
    priv, pub = _keypair()
    sha = _doc_sha256(vault)
    assert _mint(client, priv, pub, sha).status_code == 200
    assert ownership_ledger.verify_chain(DOC_ID) is True

    con = sqlite3.connect(os.environ["CC_LEDGER_DB"])
    try:
        con.execute("UPDATE ownership_tx SET salt = NULL, "
                    "commitment_hash = NULL, commit_version = NULL "
                    "WHERE doc_id = ?", (DOC_ID,))
        con.commit()
    finally:
        con.close()
    assert ownership_ledger.verify_chain(DOC_ID) is True


def test_tampered_salt_breaks_chain(client, vault):
    priv, pub = _keypair()
    sha = _doc_sha256(vault)
    assert _mint(client, priv, pub, sha).status_code == 200
    assert ownership_ledger.verify_chain(DOC_ID) is True

    con = sqlite3.connect(os.environ["CC_LEDGER_DB"])
    try:
        con.execute("UPDATE ownership_tx SET salt = ? WHERE doc_id = ?",
                    ("00" * 32, DOC_ID))
        con.commit()
    finally:
        con.close()
    assert ownership_ledger.verify_chain(DOC_ID) is False


def test_tampered_commitment_breaks_chain(client, vault):
    priv, pub = _keypair()
    sha = _doc_sha256(vault)
    assert _mint(client, priv, pub, sha).status_code == 200

    con = sqlite3.connect(os.environ["CC_LEDGER_DB"])
    try:
        con.execute("UPDATE ownership_tx SET commitment_hash = ? WHERE doc_id = ?",
                    ("ff" * 32, DOC_ID))
        con.commit()
    finally:
        con.close()
    assert ownership_ledger.verify_chain(DOC_ID) is False


def test_anchor_backend_receives_commitment_hash(client, vault, monkeypatch, tmp_path):
    monkeypatch.setenv("CC_ANCHOR_BACKEND", "bsv_testnet")
    monkeypatch.setenv("BSV_TESTNET_WIF",
                       "cMahea7zqjxrtgAbB7LSGbcQUr1uX1ojuat9jZodMN87JcbXMTcA")
    monkeypatch.setenv("BSV_PENDING_CHANGE_PATH", str(tmp_path / "pending.json"))
    import bsv_anchor

    priv, pub = _keypair()
    sha = _doc_sha256(vault)

    seen = {}

    class RecordingAnchor(bsv_anchor.BsvTestnetAnchor):
        def anchor(self, tx_hash):
            seen["digest"] = tx_hash
            return super().anchor(tx_hash)

    from unittest.mock import MagicMock, patch
    get_resp = MagicMock()
    get_resp.json.return_value = [
        {"tx_hash": "cd" * 32, "tx_pos": 1, "value": 10_000, "height": 0}]
    post_resp = MagicMock()
    post_resp.json.return_value = "deadbeef" * 8

    ownership_ledger.set_anchor_backend(RecordingAnchor())
    try:
        with patch.object(bsv_anchor.requests, "get", return_value=get_resp), \
             patch.object(bsv_anchor.requests, "post", return_value=post_resp):
            r = _mint(client, priv, pub, sha)
    finally:
        ownership_ledger.set_anchor_backend(None)
    assert r.status_code == 200
    tx = r.json()["tx"]
    assert seen["digest"] == tx["commitment_hash"]
    assert seen["digest"] != tx["tx_hash"]
    assert tx["anchor_txid"] == "deadbeef" * 8
    assert tx["anchor_status"] == "ANCHORED"