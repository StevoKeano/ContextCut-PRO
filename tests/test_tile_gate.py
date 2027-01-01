"""Tests for tile_gate.py — server-side PDF tiling + forensic watermarking."""

import hashlib
import io
import os
import time
import uuid
from pathlib import Path

import fitz
import jwt
import pytest
from fastapi.testclient import TestClient
from PIL import Image

import tile_gate


@pytest.fixture()
def vault(tmp_path, monkeypatch):
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    db = tmp_path / "audit.db"
    monkeypatch.setenv("CC_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("CC_AUDIT_DB", str(db))
    monkeypatch.setenv("CC_LEDGER_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("CC_LEASE_SECRET", "test-secret")
    tile_gate._REVOKED_SIDS.clear()

    doc = fitz.open()
    for _ in range(2):
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 100), "ContextCut forensic tile test page", fontsize=14)
    doc.save(vault_dir / "sample.pdf")
    doc.close()
    return vault_dir


@pytest.fixture()
def client(vault):
    return TestClient(tile_gate.app)


def _lease(client):
    r = client.post("/api/vault/lease",
                    json={"user_id": "alice", "doc_id": "sample.pdf"})
    assert r.status_code == 200
    return r.json()


def _tile(client, token, doc_id="sample.pdf", page=0, row=0, col=0):
    return client.get(
        f"/api/vault/tile/{doc_id}/{page}?row={row}&col={col}",
        headers={"Authorization": f"Bearer {token}"},
    )


def _events(db_path, session_id=None):
    import sqlite3
    con = sqlite3.connect(db_path)
    try:
        if session_id:
            cur = con.execute(
                "SELECT event FROM lease_log WHERE session_id = ?", (session_id,))
        else:
            cur = con.execute("SELECT event FROM lease_log")
        return [row[0] for row in cur.fetchall()]
    finally:
        con.close()


def test_lease_issuance(client, tmp_path):
    r = client.post("/api/vault/lease",
                    json={"user_id": "alice", "doc_id": "sample.pdf"})
    assert r.status_code == 200
    body = r.json()
    assert body["page_count"] == 2
    assert body["expires_in"] == 15
    assert body["session_id"]
    payload = jwt.decode(body["lease_token"], "test-secret", algorithms=["HS256"])
    assert payload["sub"] == "alice"
    assert payload["doc"] == "sample.pdf"
    assert payload["sid"] == body["session_id"]
    assert payload["exp"] - payload["iat"] == 15
    assert "LEASE_ISSUED" in _events(tmp_path / "audit.db", body["session_id"])


def test_path_traversal_rejected(client):
    r = client.post("/api/vault/lease",
                    json={"user_id": "alice", "doc_id": "../../etc/passwd"})
    assert r.status_code in (400, 404)


def test_tile_viewer_html_endpoint(client):
    r = client.get("/tile_viewer.html")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "no-store" in r.headers["cache-control"]
    expected = (Path(tile_gate.__file__).resolve().parent / "tile_viewer.html")
    if expected.is_file():
        assert r.text == expected.read_text(encoding="utf-8")
    else:
        assert r.status_code == 404


def test_tile_fetch(client):
    lease = _lease(client)
    r = _tile(client, lease["lease_token"])
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.headers["cache-control"] == "no-store, no-cache, must-revalidate, max-age=0"
    assert r.headers["pragma"] == "no-cache"
    assert r.headers["x-tile-ref"] == "p0:r0c0"
    img = Image.open(io.BytesIO(r.content))
    assert img.format == "PNG"
    assert img.size == (512, 512)
    assert "TILE_SERVED" in _events(
        os.environ["CC_AUDIT_DB"], lease["session_id"])


def test_mismatched_doc_id_forbidden(client):
    lease = _lease(client)
    r = _tile(client, lease["lease_token"], doc_id="other.pdf")
    assert r.status_code == 403


def test_close_revokes_token(client):
    lease = _lease(client)
    token = lease["lease_token"]
    assert _tile(client, token).status_code == 200
    r = client.post("/api/vault/lease/renew",
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    r = client.post("/api/vault/lease/close",
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert _tile(client, token).status_code == 401
    events = _events(os.environ["CC_AUDIT_DB"], lease["session_id"])
    assert "LEASE_CLOSED" in events
    assert "LEASE_RENEWED" in events


def test_expired_token_rejected(client, monkeypatch):
    monkeypatch.setattr(tile_gate, "LEASE_TTL", 0)
    lease = _lease(client)
    time.sleep(1.1)
    assert _tile(client, lease["lease_token"]).status_code == 401


def test_out_of_bounds_tile(client):
    lease = _lease(client)
    token = lease["lease_token"]
    assert _tile(client, token, page=99).status_code == 404
    assert _tile(client, token, row=999).status_code == 404


def test_watermark_changes_pixels(client):
    lease = _lease(client)
    token = lease["lease_token"]
    watermarked = _tile(client, token).content

    vault_dir = os.environ["CC_VAULT_DIR"]
    plain = tile_gate.render_tile(
        __import__("pathlib").Path(vault_dir) / "sample.pdf", 0, 0, 0,
        watermark_text=None)
    assert plain is not None
    assert watermarked != plain

    w_img = Image.open(io.BytesIO(watermarked)).convert("RGB")
    p_img = Image.open(io.BytesIO(plain)).convert("RGB")
    assert list(w_img.getdata()) != list(p_img.getdata())


# ---------------------------------------------------------------------------
# UUID-based flat vault storage + Ed25519 owner-scoped upload
# ---------------------------------------------------------------------------

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def _make_pdf_bytes(pages: int = 1) -> bytes:
    doc = fitz.open()
    for _ in range(pages):
        doc.new_page(width=612, height=792)
    data = doc.tobytes()
    doc.close()
    return data


def _sign_upload(private_key: Ed25519PrivateKey, content: bytes) -> str:
    digest_hex = hashlib.sha256(content).hexdigest()
    return private_key.sign(digest_hex.encode("ascii")).hex()


def _upload(client, content: bytes, private_key: Ed25519PrivateKey,
            signature: str | None = None, filename: str = "seller.pdf"):
    if signature is None:
        signature = _sign_upload(private_key, content)
    return client.post(
        "/api/vault/upload",
        files={"file": (filename, io.BytesIO(content), "application/pdf")},
        data={"owner_pubkey": private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw).hex(),
            "signature": signature},
    )


def test_two_owners_same_name_distinct_uuids(client):
    import hashlib
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    key_a = Ed25519PrivateKey.generate()
    key_b = Ed25519PrivateKey.generate()
    content_a = _make_pdf_bytes(pages=2)
    content_b = _make_pdf_bytes(pages=1)

    r_a = _upload(client, content_a, key_a)
    r_b = _upload(client, content_b, key_b)
    assert r_a.status_code == 200
    assert r_b.status_code == 200

    body_a, body_b = r_a.json(), r_b.json()
    assert body_a["original_name"] == "seller.pdf"
    assert body_b["original_name"] == "seller.pdf"
    assert body_a["doc_id"] != body_b["doc_id"]
    assert uuid.UUID(body_a["doc_id"]).version == 4
    assert uuid.UUID(body_b["doc_id"]).version == 4
    assert body_a["sha256"] != body_b["sha256"]
    assert body_a["page_count"] == 2
    assert body_b["page_count"] == 1

    vault_dir = os.environ["CC_VAULT_DIR"]
    assert (Path(vault_dir) / f"{body_a['doc_id']}.pdf").is_file()
    assert (Path(vault_dir) / f"{body_b['doc_id']}.pdf").is_file()
    assert not (Path(vault_dir) / "seller.pdf").exists()

    # Isolated lookups: each owner only sees their own row.
    pub_a = key_a.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw).hex()
    pub_b = key_b.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw).hex()

    r_docs_a = client.get("/api/vault/docs", params={"owner_pubkey": pub_a})
    r_docs_b = client.get("/api/vault/docs", params={"owner_pubkey": pub_b})
    assert r_docs_a.status_code == 200
    assert r_docs_b.status_code == 200
    docs_a = r_docs_a.json()["docs"]
    docs_b = r_docs_b.json()["docs"]
    assert [d["doc_id"] for d in docs_a] == [body_a["doc_id"]]
    assert [d["doc_id"] for d in docs_b] == [body_b["doc_id"]]

    # Owner-scoped name resolution: same original_name, different owners.
    r_lease_a = client.post("/api/vault/lease",
                            json={"user_id": "alice", "doc_id": "seller.pdf",
                                  "owner_pubkey": pub_a})
    r_lease_b = client.post("/api/vault/lease",
                            json={"user_id": "bob", "doc_id": "seller.pdf",
                                  "owner_pubkey": pub_b})
    assert r_lease_a.status_code == 200
    assert r_lease_b.status_code == 200
    assert r_lease_a.json()["page_count"] == 2
    assert r_lease_b.json()["page_count"] == 1


def test_upload_invalid_signature_rejected(client):
    key = Ed25519PrivateKey.generate()
    other_key = Ed25519PrivateKey.generate()
    content = _make_pdf_bytes(pages=1)

    r = _upload(client, content, key,
                 signature=_sign_upload(other_key, content))
    assert r.status_code == 401
    assert r.json()["error"] == "invalid signature"

    r = _upload(client, content, key, signature="deadbeef")
    assert r.status_code == 401

    vault_dir = os.environ["CC_VAULT_DIR"]
    assert [p for p in Path(vault_dir).glob("*.pdf") if p.name != "sample.pdf"] == []


def test_upload_rejects_non_pdf(client):
    key = Ed25519PrivateKey.generate()
    content = b"not a pdf at all"
    r = _upload(client, content, key)
    assert r.status_code == 400
    assert "PDF" in r.json()["error"]


def test_lease_and_tile_via_uuid_doc_id(client):
    key = Ed25519PrivateKey.generate()
    content = _make_pdf_bytes(pages=2)
    r = _upload(client, content, key)
    assert r.status_code == 200
    doc_id = r.json()["doc_id"]

    r = client.post("/api/vault/lease",
                    json={"user_id": "alice", "doc_id": doc_id})
    assert r.status_code == 200
    lease = r.json()
    assert lease["page_count"] == 2

    r = _tile(client, lease["lease_token"], doc_id=doc_id)
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    img = Image.open(io.BytesIO(r.content))
    assert img.size == (512, 512)

    events = _events(os.environ["CC_AUDIT_DB"], lease["session_id"])
    assert "TILE_SERVED" in events


def test_unsigned_mint_rejected(client):
    """Tier 1 MINT requires a signature — blank signature must be rejected."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization

    key = Ed25519PrivateKey.generate()
    pub_hex = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw).hex()
    content = _make_pdf_bytes(pages=1)
    doc_sha256 = hashlib.sha256(content).hexdigest()

    r = client.post("/api/vault/ownership/mint", json={
        "doc_id": "sample.pdf",
        "doc_sha256": doc_sha256,
        "owner_pubkey": pub_hex,
        "signature": "",
    })
    assert r.status_code == 403
    assert "invalid signature" in r.json()["error"]


def _mint_receipted(client, key) -> dict:
    import base64
    import ownership_ledger
    content = _make_pdf_bytes(pages=1)
    doc_sha256 = hashlib.sha256(content).hexdigest()
    pub_b64 = base64.b64encode(key.public_key().public_bytes_raw()).decode()
    payload = ownership_ledger.build_sign_payload(
        "sample.pdf", doc_sha256, "MINT", pub_b64, None, "")
    sig = base64.b64encode(key.sign(
        ownership_ledger.canonical_json(payload).encode())).decode()
    r = client.post("/api/vault/ownership/mint", json={
        "doc_id": "sample.pdf",
        "doc_sha256": doc_sha256,
        "owner_pubkey": pub_b64,
        "signature": sig,
    })
    assert r.status_code == 200
    return r.json()


def test_mint_response_includes_receipt_without_proof_token(client):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    body = _mint_receipted(client, key)
    receipt = body["receipt"]
    assert receipt["receipt_version"] == "cc-receipt-v1"
    assert receipt["commit_version"] == "cc-commit-v1"
    assert receipt["tx_hash"] == body["tx"]["tx_hash"]
    assert receipt["commitment_hash"] == body["tx"]["commitment_hash"]
    assert receipt["salt"] == body["tx"]["salt"]
    assert "seal_digest" not in receipt
    assert "proof" not in receipt
    assert receipt["proof_kind"] is None


def test_receipt_endpoint_requires_bearer(client):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    body = _mint_receipted(client, key)
    tx_hash = body["tx"]["tx_hash"]
    r = client.get(f"/api/vault/ownership/sample.pdf/receipt/{tx_hash}")
    assert r.status_code == 401


def test_receipt_endpoint_owner_lease_succeeds(client):
    import base64
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    body = _mint_receipted(client, key)
    tx_hash = body["tx"]["tx_hash"]
    pub_b64 = base64.b64encode(key.public_key().public_bytes_raw()).decode()

    lease = client.post("/api/vault/lease",
                        json={"user_id": pub_b64, "doc_id": "sample.pdf"})
    assert lease.status_code == 200
    r = client.get(f"/api/vault/ownership/sample.pdf/receipt/{tx_hash}",
                   headers={"Authorization": f"Bearer {lease.json()['lease_token']}"})
    assert r.status_code == 200
    receipt = r.json()["receipt"]
    assert receipt["tx_hash"] == tx_hash
    assert receipt["action"] == "MINT"
    assert "seal_digest" not in receipt


def test_receipt_endpoint_non_owner_lease_forbidden(client):
    import base64
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    other = Ed25519PrivateKey.generate()
    body = _mint_receipted(client, key)
    tx_hash = body["tx"]["tx_hash"]
    pub_b64 = base64.b64encode(key.public_key().public_bytes_raw()).decode()
    other_b64 = base64.b64encode(other.public_key().public_bytes_raw()).decode()

    # The lease endpoint is itself ownership-gated, so mint a second doc for
    # the non-owner key and use that lease against the first doc's receipt.
    other_content = _make_pdf_bytes(pages=1)
    r_other = _upload(client, other_content, other)
    assert r_other.status_code == 200
    other_doc_id = r_other.json()["doc_id"]
    lease = client.post("/api/vault/lease",
                        json={"user_id": other_b64, "doc_id": other_doc_id})
    assert lease.status_code == 200
    r = client.get(f"/api/vault/ownership/sample.pdf/receipt/{tx_hash}",
                   headers={"Authorization": f"Bearer {lease.json()['lease_token']}"})
    assert r.status_code == 403


def test_receipt_endpoint_unknown_tx_404(client):
    import base64
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    body = _mint_receipted(client, key)
    pub_b64 = base64.b64encode(key.public_key().public_bytes_raw()).decode()
    lease = client.post("/api/vault/lease",
                        json={"user_id": pub_b64, "doc_id": "sample.pdf"})
    assert lease.status_code == 200
    r = client.get("/api/vault/ownership/sample.pdf/receipt/" + "ab" * 32,
                   headers={"Authorization": f"Bearer {lease.json()['lease_token']}"})
    assert r.status_code == 404


def test_public_ownership_state_does_not_leak_salt(client):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    _mint_receipted(client, key)
    state = client.get("/api/vault/ownership/sample.pdf").json()
    assert "salt" not in state
    assert "commitment_hash" not in state


def test_unsigned_transfer_rejected(client):
    """Tier 1 TRANSFER requires a signature — blank signature must be rejected."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    import base64

    key_a = Ed25519PrivateKey.generate()
    key_b = Ed25519PrivateKey.generate()
    pub_a = base64.b64encode(key_a.public_key().public_bytes_raw()).decode()
    pub_b = base64.b64encode(key_b.public_key().public_bytes_raw()).decode()
    content = _make_pdf_bytes(pages=1)
    doc_sha256 = hashlib.sha256(content).hexdigest()

    import ownership_ledger
    payload = ownership_ledger.build_sign_payload(
        "sample.pdf", doc_sha256, "MINT", pub_a, None, "")
    sig_mint = base64.b64encode(key_a.sign(
        ownership_ledger.canonical_json(payload).encode())).decode()

    r_mint = client.post("/api/vault/ownership/mint", json={
        "doc_id": "sample.pdf",
        "doc_sha256": doc_sha256,
        "owner_pubkey": pub_a,
        "signature": sig_mint,
    })
    assert r_mint.status_code == 200

    r_transfer = client.post("/api/vault/ownership/transfer", json={
        "doc_id": "sample.pdf",
        "from_pubkey": pub_a,
        "to_pubkey": pub_b,
        "signature": "",
    })
    assert r_transfer.status_code == 403
    assert "invalid signature" in r_transfer.json()["error"]

def test_transfer_receipt_accessible_to_buyer_immediately(client, vault):
    import base64
    import hashlib
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    import ownership_ledger

    def _gen_keypair():
        priv = Ed25519PrivateKey.generate()
        pub_b64 = base64.b64encode(
            priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        ).decode()
        return priv, pub_b64

    def _sign_tx(priv, doc_id, sha, action, from_pub, to_pub, prev_tx):
        payload = ownership_ledger.build_sign_payload(
            doc_id, sha, action, from_pub, to_pub, prev_tx
        )
        msg = ownership_ledger.canonical_json(payload).encode()
        return base64.b64encode(priv.sign(msg)).decode()

    seller_priv, seller_pub = _gen_keypair()
    buyer_priv, buyer_pub = _gen_keypair()
    doc_id = "sample.pdf"
    sha = hashlib.sha256((vault / doc_id).read_bytes()).hexdigest()

    mint_resp = client.post(
        "/api/vault/ownership/mint",
        json={
            "doc_id": doc_id,
            "doc_sha256": sha,
            "owner_pubkey": seller_pub,
            "signature": _sign_tx(seller_priv, doc_id, sha, "MINT", seller_pub, None, ""),
        },
    )
    assert mint_resp.status_code == 200
    prev_tx = mint_resp.json()["tx"]["tx_hash"]

    xfer_resp = client.post(
        "/api/vault/ownership/transfer",
        json={
            "doc_id": doc_id,
            "from_pubkey": seller_pub,
            "to_pubkey": buyer_pub,
            "signature": _sign_tx(seller_priv, doc_id, sha, "TRANSFER", seller_pub, buyer_pub, prev_tx),
        },
    )
    assert xfer_resp.status_code == 200
    xfer_tx = xfer_resp.json()["tx"]["tx_hash"]

    lease_resp = client.post("/api/vault/lease", json={"user_id": buyer_pub, "doc_id": doc_id})
    assert lease_resp.status_code == 200
    buyer_token = lease_resp.json()["lease_token"]

    receipt_resp = client.get(
        f"/api/vault/ownership/{doc_id}/receipt/{xfer_tx}",
        headers={"Authorization": f"Bearer {buyer_token}"},
    )
    assert receipt_resp.status_code == 200
    receipt = receipt_resp.json()["receipt"]
    assert receipt["action"] == "TRANSFER"
    assert receipt["to_pubkey"] == buyer_pub
    assert receipt["salt"]


def test_receipt_null_batch_and_merkle_proof_on_unbatched_mint(client):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    body = _mint_receipted(client, key)
    receipt = body["receipt"]
    assert receipt["batch"] is None
    assert receipt["merkle_proof"] is None


def test_receipt_redaction_omits_seal_digest_and_proof_token(client):
    import base64
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    body = _mint_receipted(client, key)
    tx_hash = body["tx"]["tx_hash"]
    pub_b64 = base64.b64encode(key.public_key().public_bytes_raw()).decode()

    mint_receipt = body["receipt"]
    assert "seal_digest" not in mint_receipt
    assert "token" not in (mint_receipt.get("proof") or {})
    assert mint_receipt.get("proof_kind") is None

    lease = client.post("/api/vault/lease",
                        json={"user_id": pub_b64, "doc_id": "sample.pdf"})
    assert lease.status_code == 200
    r = client.get(f"/api/vault/ownership/sample.pdf/receipt/{tx_hash}",
                   headers={"Authorization": f"Bearer {lease.json()['lease_token']}"})
    assert r.status_code == 200
    receipt = r.json()["receipt"]
    assert "seal_digest" not in receipt
    assert "token" not in (receipt.get("proof") or {})
    assert receipt.get("proof_kind") is None


def test_receipt_batched_merkle_proof_and_redaction():
    import json

    merkle_proof_list = ["aa" * 32, "bb" * 32, "cc" * 32]
    tx = {
        "batch_id": "batch-0001",
        "anchor_txid": "ff" * 32,
        "merkle_root": "dd" * 32,
        "merkle_proof": json.dumps(merkle_proof_list),
        "seal_digest": "ee" * 32,
    }
    proof = {"kind": "lease", "token": "secret-tok", "actor_label": "alice"}

    receipt = tile_gate._build_receipt(tx, proof=proof)

    assert receipt["batch"] == {
        "batch_id": "batch-0001",
        "version": "v2",
        "merkle_root": "dd" * 32,
        "anchor_txid": "ff" * 32,
    }
    assert receipt["merkle_proof"] == merkle_proof_list
    assert not isinstance(receipt["merkle_proof"], str)
    assert "seal_digest" not in receipt
    assert "token" not in receipt
    assert receipt["proof_kind"] == "lease"


def test_receipt_unbatched_null_path_and_redaction():
    tx = {
        "batch_id": None,
        "merkle_proof": None,
        "seal_digest": "ee" * 32,
    }
    proof = {"kind": "lease", "token": "secret-tok", "actor_label": "alice"}

    receipt = tile_gate._build_receipt(tx, proof=proof)

    assert receipt["batch"] is None
    assert receipt["merkle_proof"] is None
    assert "seal_digest" not in receipt
    assert "token" not in receipt
    assert receipt["proof_kind"] == "lease"


# ---------------------------------------------------------------------------
# Lease token enforcement: expiry, scope, revocation, doc binding, TTL
# ---------------------------------------------------------------------------

def _raw_token(sub="alice", doc="sample.pdf", sid=None, scope="lease",
                ttl=15):
    now = int(time.time())
    payload = {
        "sub": sub,
        "doc": doc,
        "sid": sid or uuid.uuid4().hex,
        "iat": now,
        "exp": now + ttl,
    }
    if scope is not None:
        payload["scope"] = scope
    return jwt.encode(payload, "test-secret", algorithm="HS256")


def test_expired_token_401_on_tile_renew_and_receipt(client):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    import base64
    key = Ed25519PrivateKey.generate()
    body = _mint_receipted(client, key)
    tx_hash = body["tx"]["tx_hash"]
    pub_b64 = base64.b64encode(key.public_key().public_bytes_raw()).decode()

    expired = _raw_token(sub=pub_b64, ttl=-5)
    assert _tile(client, expired).status_code == 401
    r = client.post("/api/vault/lease/renew",
                    headers={"Authorization": f"Bearer {expired}"})
    assert r.status_code == 401
    r = client.get(f"/api/vault/ownership/sample.pdf/receipt/{tx_hash}",
                   headers={"Authorization": f"Bearer {expired}"})
    assert r.status_code == 401


def test_missing_scope_fails_closed(client):
    token = _raw_token(scope=None)
    assert _tile(client, token).status_code == 401
    r = client.post("/api/vault/lease/renew",
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


@pytest.mark.parametrize("scope", ["write", "transfer", "freeze", "mint",
                                   "read-write", "lease:write", ""])
def test_non_read_scope_fails_closed(client, scope):
    token = _raw_token(scope=scope)
    assert _tile(client, token).status_code == 401
    r = client.post("/api/vault/lease/renew",
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


@pytest.mark.parametrize("scope", ["read", "READ", "lease", " lease "])
def test_read_scope_accepted(client, scope):
    token = _raw_token(scope=scope)
    assert _tile(client, token).status_code == 200


def test_revoked_sid_401_on_tile_and_renew(client):
    lease = _lease(client)
    sid = lease["session_id"]
    tile_gate._REVOKED_SIDS.add(sid)
    token = _raw_token(sid=sid)
    assert _tile(client, token).status_code == 401
    r = client.post("/api/vault/lease/renew",
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


def test_revoked_owner_pubkey_normalized_401(client):
    import base64
    import sqlite3
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(key.public_key().public_bytes_raw()).decode()
    pub_hex = key.public_key().public_bytes_raw().hex()

    con = sqlite3.connect(os.environ["CC_AUDIT_DB"])
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS revoked_owners("
            "doc_id TEXT, owner_pubkey TEXT, revoked_at TEXT, "
            "PRIMARY KEY(doc_id, owner_pubkey))")
        con.execute(
            "INSERT OR REPLACE INTO revoked_owners(doc_id, owner_pubkey, revoked_at) "
            "VALUES (?, ?, ?)",
            ("sample.pdf", pub_hex, "2026-01-01T00:00:00+00:00"))
        con.commit()
    finally:
        con.close()

    # Token subject in base64 form must match the hex-normalized revoked row.
    token = _raw_token(sub=pub_b64)
    assert _tile(client, token).status_code == 401
    r = client.post("/api/vault/lease/renew",
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


def test_doc_claim_mismatch_403(client):
    token = _raw_token(doc="sample.pdf")
    r = _tile(client, token, doc_id="other.pdf")
    assert r.status_code == 403
    assert r.json()["error"] == "lease not valid for this document"


def test_ttl_zero_or_negative_rejected_at_issuance(client):
    for bad_ttl in (0, -1, -15, "abc"):
        r = client.post("/api/vault/lease",
                        json={"user_id": "alice", "doc_id": "sample.pdf",
                              "ttl": bad_ttl})
        assert r.status_code == 400, f"ttl={bad_ttl!r} should be rejected"
        assert r.json()["error"] == "ttl must be a positive integer"


def test_ttl_clamped_to_maximum(client, monkeypatch):
    monkeypatch.setenv("CC_MAX_LEASE_TTL", "30")
    r = client.post("/api/vault/lease",
                    json={"user_id": "alice", "doc_id": "sample.pdf",
                          "ttl": 3600})
    assert r.status_code == 200
    assert r.json()["expires_in"] == 30
    payload = jwt.decode(r.json()["lease_token"], "test-secret",
                         algorithms=["HS256"])
    assert payload["exp"] - payload["iat"] == 30

    r = client.post("/api/vault/lease",
                    json={"user_id": "alice", "doc_id": "sample.pdf",
                          "ttl": 5})
    assert r.status_code == 200
    assert r.json()["expires_in"] == 5

def test_vault_tile_epoch_store_retired_device_and_stale_epoch(client, vault, monkeypatch, tmp_path):
    """Verify /api/vault/tile enforces 403 DEVICE_RETIRED and 403 STALE_EPOCH via CC_EPOCH_STORE_PATH."""
    import fitz

    from epoch_store import EpochStore
    from key_epoch_draft import EpochPolicyState

    doc_id = "seller.pdf"
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((72, 100), "Seller test page", fontsize=14)
    doc.save(vault / doc_id)
    doc.close()

    lease = client.post(
        "/api/vault/lease",
        json={"user_id": "alice", "doc_id": doc_id},
    )
    assert lease.status_code == 200
    lease_body = lease.json()
    token = lease_body["lease_token"]
    payload = jwt.decode(token, "test-secret", algorithms=["HS256"])

    db_path = tmp_path / "key_epochs_test.sqlite3"
    store = EpochStore(db_path)
    store.save(
        EpochPolicyState(
            doc_id=doc_id,
            key_epoch=2,
            active_owner_pubkey=payload["sub"],
            recovery_pubkey=None,
            quarantined=False,
            retired_devices={"dev-retired-1"},
        )
    )
    monkeypatch.setenv("CC_EPOCH_STORE_PATH", str(db_path))

    # Inject device_id / key_epoch into decoded token if _lease_identity_ok reads them
    # from the decoded lease payload; if the route re-decodes the JWT, verify 401 vs 403.
    def _signed_token(device_id: str, key_epoch: int) -> str:
        mutated = dict(payload)
        mutated["device_id"] = device_id
        mutated["key_epoch"] = key_epoch
        return jwt.encode(mutated, "test-secret", algorithm="HS256")

    resp_retired = _tile(client, _signed_token("dev-retired-1", 2), doc_id=doc_id)
    assert resp_retired.status_code == 403, resp_retired.text
    assert resp_retired.json().get("error") == "DEVICE_RETIRED"

    resp_stale = _tile(client, _signed_token("dev-active-1", 1), doc_id=doc_id)
    assert resp_stale.status_code == 403, resp_stale.text
    assert resp_stale.json().get("error") == "STALE_EPOCH"


def test_lease_and_renew_include_and_preserve_device_id_and_key_epoch(
    client, vault, monkeypatch, tmp_path
):
    """Verify /api/vault/lease mints device_id/key_epoch and /api/vault/lease/renew preserves them."""
    import jwt

    from epoch_store import EpochStore
    from key_epoch_draft import EpochPolicyState

    doc_id = "sample.pdf"
    owner_pubkey = "alice"
    device_id = "dev-ipad-01"
    expected_epoch = 3

    db_path = tmp_path / "key_epochs_lease_claims.sqlite3"
    store = EpochStore(db_path)
    store.save(
        EpochPolicyState(
            doc_id=doc_id,
            key_epoch=expected_epoch,
            active_owner_pubkey=owner_pubkey,
            recovery_pubkey=None,
            quarantined=False,
            retired_devices=set(),
        )
    )
    monkeypatch.setenv("CC_EPOCH_STORE_PATH", str(db_path))

    issued = client.post(
        "/api/vault/lease",
        json={
            "user_id": owner_pubkey,
            "doc_id": doc_id,
            "device_id": device_id,
        },
    )
    assert issued.status_code == 200, issued.text
    issued_body = issued.json()

    issued_claims = jwt.decode(
        issued_body["lease_token"], "test-secret", algorithms=["HS256"]
    )
    assert issued_claims["sub"] == owner_pubkey
    assert issued_claims["doc"] == doc_id
    assert issued_claims["sid"] == issued_body["session_id"]
    assert issued_claims["device_id"] == device_id
    assert issued_claims["key_epoch"] == expected_epoch

    renewed = client.post(
        "/api/vault/lease/renew",
        headers={"Authorization": f"Bearer {issued_body['lease_token']}"},
    )
    assert renewed.status_code == 200, renewed.text
    renewed_body = renewed.json()

    renewed_claims = jwt.decode(
        renewed_body["lease_token"], "test-secret", algorithms=["HS256"]
    )
    assert renewed_claims["sub"] == owner_pubkey
    assert renewed_claims["doc"] == doc_id
    assert renewed_claims["sid"] == issued_body["session_id"]
    assert renewed_claims["device_id"] == device_id
    assert renewed_claims["key_epoch"] == expected_epoch
