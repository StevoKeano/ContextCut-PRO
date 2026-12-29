"""Tests for tile_gate.py — server-side PDF tiling + forensic watermarking."""

import io
import os
import time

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