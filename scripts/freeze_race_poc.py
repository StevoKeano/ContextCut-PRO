#!/usr/bin/env python3
"""
freeze_race_poc.py — proof-of-concept for the freeze-vs-lease race ordering.

Runs entirely inside a tempfile.TemporaryDirectory(): isolated vault, audit DB,
ownership ledger, and CC_EPOCH_STORE_PATH. Never touches /var/lib/contextcut/.

Ordering A (freeze_first): retire "dev-race-01" in the EpochStore BEFORE any
lease is issued -> subsequent renew/tile attempts return 403 DEVICE_RETIRED.

Ordering B (receipt_first): issue a valid lease/tile (200) and capture the
receipt, then retire "dev-race-01" -> subsequent renew/tile return 403 while
the prior receipt remains recorded in the ledger.

Exits 0 only when both orderings match.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

import fitz  # noqa: E402
import jwt  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import ownership_ledger  # noqa: E402
from epoch_store import EpochStore  # noqa: E402
from key_epoch_draft import EpochPolicyState  # noqa: E402

DOC_ID = "poc-race-check.pdf"
DEVICE_ID = "dev-race-01"
LEASE_SECRET = "poc-freeze-race-secret-0123456789"

results: list[dict] = []


def record(step: str, passed: bool, detail: str = "") -> None:
    results.append({"step": step, "pass": bool(passed), "detail": detail})


def make_pdf(path: Path) -> None:
    doc = fitz.open()
    try:
        page = doc.new_page()
        page.insert_text((72, 72), "freeze race POC")
        doc.save(str(path))
    finally:
        doc.close()


def decode(token: str) -> dict:
    return jwt.decode(token, LEASE_SECRET, algorithms=["HS256"])


def seed_epoch_store(store: EpochStore) -> None:
    store.save(EpochPolicyState(
        doc_id=DOC_ID,
        key_epoch=1,
        active_owner_pubkey="",
        retired_devices=set(),
    ))


def retire_device(store: EpochStore) -> None:
    state = store.load(DOC_ID)
    state.retired_devices.add(DEVICE_ID)
    store.save(state)


def issue_lease(client: TestClient, owner_pubkey: str) -> dict:
    r = client.post("/api/vault/lease", json={
        "user_id": owner_pubkey,
        "doc_id": DOC_ID,
        "owner_pubkey": owner_pubkey,
        "device_id": DEVICE_ID,
    })
    return r


def fetch_tile(client: TestClient, token: str):
    return client.get(f"/api/vault/tile/{DOC_ID}/0",
                      headers={"Authorization": f"Bearer {token}"})


def renew(client: TestClient, token: str):
    return client.post("/api/vault/lease/renew",
                       headers={"Authorization": f"Bearer {token}"})


def mint_doc(client: TestClient, key: Ed25519PrivateKey, owner_pubkey: str) -> dict:
    """Upload a throwaway PDF and mint its ownership record; returns the
    mint response (tx + receipt)."""
    doc = fitz.open()
    try:
        doc.new_page()
        content = doc.tobytes()
    finally:
        doc.close()

    doc_sha256 = hashlib.sha256(content).hexdigest()
    payload = ownership_ledger.build_sign_payload(
        DOC_ID, doc_sha256, "MINT", owner_pubkey, None, "")
    sig = base64.b64encode(key.sign(
        ownership_ledger.canonical_json(payload).encode())).decode()

    r = client.post("/api/vault/upload", files={
        "file": ("poc-race-check.pdf", content, "application/pdf"),
        "owner_pubkey": (None, owner_pubkey),
        "signature": (None, key.sign(doc_sha256.encode("ascii")).hex()),
    })
    assert r.status_code == 200, f"upload failed: {r.status_code} {r.text[:200]}"

    r = client.post("/api/vault/ownership/mint", json={
        "doc_id": DOC_ID,
        "doc_sha256": doc_sha256,
        "owner_pubkey": owner_pubkey,
        "signature": sig,
    })
    assert r.status_code == 200, f"mint failed: {r.status_code} {r.text[:200]}"
    return r.json()


def freeze_first(store: EpochStore, client: TestClient, owner_pubkey: str) -> dict:
    """Retire the device BEFORE issuing any lease; renew/tile must 403."""
    retire_device(store)

    r = issue_lease(client, owner_pubkey)
    lease_ok = r.status_code == 200
    token = r.json()["lease_token"] if lease_ok else ""
    record("freeze_first.lease_issued", lease_ok, f"status={r.status_code}")

    r = fetch_tile(client, token)
    tile_ok = r.status_code == 403 and r.json().get("error") == "DEVICE_RETIRED"
    record("freeze_first.tile_403_device_retired", tile_ok,
           f"status={r.status_code} body={r.text[:120]}")

    r = renew(client, token)
    renew_ok = r.status_code == 403 and r.json().get("error") == "DEVICE_RETIRED"
    record("freeze_first.renew_403_device_retired", renew_ok,
           f"status={r.status_code} body={r.text[:120]}")

    return {"lease_issued": lease_ok, "tile_403": tile_ok, "renew_403": renew_ok}


def receipt_first(store: EpochStore, client: TestClient,
                  owner_pubkey: str, key: Ed25519PrivateKey) -> dict:
    """Issue a valid lease/tile (200), capture the receipt, then retire the
    device; renew/tile must 403 while the receipt stays recorded."""
    r = issue_lease(client, owner_pubkey)
    lease_ok = r.status_code == 200
    token = r.json()["lease_token"] if lease_ok else ""
    record("receipt_first.lease_issued", lease_ok, f"status={r.status_code}")

    r = fetch_tile(client, token)
    tile_ok = r.status_code == 200 and r.headers.get("content-type") == "image/png"
    record("receipt_first.tile_200", tile_ok, f"status={r.status_code}")

    r = renew(client, token)
    renew_ok = r.status_code == 200
    record("receipt_first.renew_200", renew_ok, f"status={r.status_code}")

    mint_body = mint_doc(client, key, owner_pubkey)
    tx_hash = mint_body["tx"]["tx_hash"]
    receipt = mint_body["receipt"]
    record("receipt_first.receipt_captured",
           receipt.get("action") == "MINT" and receipt.get("tx_hash") == tx_hash,
           f"tx_hash={tx_hash[:16]}")

    retire_device(store)

    r = fetch_tile(client, token)
    tile_ok = r.status_code == 403 and r.json().get("error") == "DEVICE_RETIRED"
    record("receipt_first.tile_403_after_retire", tile_ok,
           f"status={r.status_code} body={r.text[:120]}")

    r = renew(client, token)
    renew_ok = r.status_code == 403 and r.json().get("error") == "DEVICE_RETIRED"
    record("receipt_first.renew_403_after_retire", renew_ok,
           f"status={r.status_code} body={r.text[:120]}")

    tx = ownership_ledger.get_tx(DOC_ID, tx_hash)
    receipt_still_recorded = tx is not None and tx.get("action") == "MINT"
    record("receipt_first.receipt_remains_recorded", receipt_still_recorded,
           f"tx_hash={tx_hash[:16]}")

    return {"lease_issued": lease_ok, "tile_200": tile_ok, "renew_200": renew_ok,
            "tile_403_after_retire": tile_ok,
            "renew_403_after_retire": renew_ok,
            "receipt_remains_recorded": receipt_still_recorded}


def main() -> int:
    import tile_gate  # imported lazily after env is set below

    with tempfile.TemporaryDirectory(prefix="cc-freeze-race-poc-") as tmp:
        tmp_path = Path(tmp)
        vault = tmp_path / "vault"
        vault.mkdir()
        make_pdf(vault / DOC_ID)

        os.environ["CC_VAULT_DIR"] = str(vault)
        os.environ["CC_AUDIT_DB"] = str(tmp_path / "lease_audit.db")
        os.environ["CC_LEDGER_DB"] = str(tmp_path / "ownership_ledger.db")
        os.environ["CC_EPOCH_STORE_PATH"] = str(tmp_path / "key_epochs.sqlite3")
        os.environ["CC_LEASE_SECRET"] = LEASE_SECRET
        os.environ["CC_ANCHOR_BACKEND"] = "noop"

        store = EpochStore(os.environ["CC_EPOCH_STORE_PATH"])
        seed_epoch_store(store)

        key = Ed25519PrivateKey.generate()
        owner_pubkey = base64.b64encode(
            key.public_key().public_bytes_raw()).decode()

        with TestClient(tile_gate.app) as client:
            ordering_a = freeze_first(store, client, owner_pubkey)

            seed_epoch_store(store)
            ordering_b = receipt_first(store, client, owner_pubkey, key)

    all_passed = all(item["pass"] for item in results)
    report = {
        "all_passed": all_passed,
        "doc_id": DOC_ID,
        "device_id": DEVICE_ID,
        "orderings": {"freeze_first": ordering_a, "receipt_first": ordering_b},
        "steps": results,
    }
    print(json.dumps(report, indent=2))
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())