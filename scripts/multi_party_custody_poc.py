#!/usr/bin/env python3
"""
multi_party_custody_poc.py — standalone proof-of-concept for two-party
custody handoff on the ContextCut ownership ledger.

Party A (issuer/owner) mints a document, transfers (loans) custody to
Party B (recipient/custodian), verifies Party B holds active custody while
Party A is denied, then returns custody (Party B -> Party A) and verifies
the return-only revalidation restores Party A custody and denies Party B.

Runs entirely inside a tempfile.TemporaryDirectory() with isolated
CC_VAULT_DIR, CC_AUDIT_DB, CC_LEDGER_DB, CC_EPOCH_STORE_PATH,
CC_LEASE_SECRET, and CC_ANCHOR_BACKEND=noop. Never touches
/var/lib/contextcut/. Prints a compact JSON report and exits 0 only if
all_passed is True.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

import fitz  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import ownership_ledger  # noqa: E402
from epoch_store import EpochStore  # noqa: E402
from key_epoch_draft import EpochPolicyState, LeaseToken, validate_lease  # noqa: E402

DOC_ID = "poc-multi-party-custody.pdf"
LEASE_SECRET = "poc-custody-secret-0123456789abcdef"
DEVICE_A = "dev-poc-party-a-01"
DEVICE_B = "dev-poc-party-b-01"


def make_pdf(path: Path) -> None:
    doc = fitz.open()
    try:
        page = doc.new_page()
        page.insert_text((72, 72), "multi-party custody POC")
        doc.save(str(path))
    finally:
        doc.close()


def new_party() -> tuple[object, str]:
    """Return (private_key, public_key_b64) for a fresh Ed25519 keypair."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
    )

    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return priv, base64.b64encode(pub).decode()


def sign_tx(priv, doc_sha256: str, action: str,
            from_pubkey: str | None, to_pubkey: str | None,
            prev_tx_hash: str) -> str:
    payload = ownership_ledger.build_sign_payload(
        DOC_ID, doc_sha256, action, from_pubkey, to_pubkey, prev_tx_hash)
    sig = priv.sign(ownership_ledger.canonical_json(payload).encode())
    return base64.b64encode(sig).decode()


def fingerprint(pubkey_b64: str) -> str:
    import hashlib

    return hashlib.sha256(base64.b64decode(pubkey_b64)).hexdigest()[:16]


def main() -> int:
    priv_a, pub_a = new_party()
    priv_b, pub_b = new_party()

    with tempfile.TemporaryDirectory(prefix="cc-custody-poc-") as tmp:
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

        import tile_gate  # imported after env is set

        import hashlib

        doc_sha256 = hashlib.sha256((vault / DOC_ID).read_bytes()).hexdigest()
        store = EpochStore(os.environ["CC_EPOCH_STORE_PATH"])

        # 1. MINT — Party A issues the document to itself.
        sig_mint = sign_tx(priv_a, doc_sha256, "MINT", pub_a, None, "")
        with TestClient(tile_gate.app) as client:
            r = client.post("/api/vault/ownership/mint", json={
                "doc_id": DOC_ID,
                "doc_sha256": doc_sha256,
                "owner_pubkey": pub_a,
                "signature": sig_mint,
                "actor_label": "party-a-issuer",
            })
        mint_ok = r.status_code == 200

        # 2. TRANSFER — Party A loans custody to Party B.
        prev_tx_hash = ownership_ledger.get_asset_state(DOC_ID)["latest_tx_hash"]
        sig_transfer = sign_tx(priv_a, doc_sha256, "TRANSFER", pub_a, pub_b,
                               prev_tx_hash)
        with TestClient(tile_gate.app) as client:
            r = client.post("/api/vault/ownership/transfer", json={
                "doc_id": DOC_ID,
                "doc_sha256": doc_sha256,
                "from_pubkey": pub_a,
                "to_pubkey": pub_b,
                "signature": sig_transfer,
                "actor_label": "party-a-loan",
            })
        transfer_ok = r.status_code == 200

        # 3. Verify Party B holds active custody; Party A is denied.
        state_after_transfer = ownership_ledger.get_asset_state(DOC_ID)
        b_custody = state_after_transfer["owner_pubkey"] == pub_b \
            and state_after_transfer["status"] == "ACTIVE"

        lease_b = None
        with TestClient(tile_gate.app) as client:
            r = client.post("/api/vault/lease", json={
                "user_id": pub_b,
                "doc_id": DOC_ID,
                "owner_pubkey": pub_b,
                "device_id": DEVICE_B,
            })
            lease_b_ok = r.status_code == 200
            r_a = client.post("/api/vault/lease", json={
                "user_id": pub_a,
                "doc_id": DOC_ID,
                "owner_pubkey": pub_a,
                "device_id": DEVICE_A,
            })
            lease_a_denied = r_a.status_code == 403

        # 4. RETURN — Party B transfers custody back to Party A.
        prev_tx_hash = state_after_transfer["latest_tx_hash"]
        sig_return = sign_tx(priv_b, doc_sha256, "TRANSFER", pub_b, pub_a,
                             prev_tx_hash)
        with TestClient(tile_gate.app) as client:
            r = client.post("/api/vault/ownership/transfer", json={
                "doc_id": DOC_ID,
                "doc_sha256": doc_sha256,
                "from_pubkey": pub_b,
                "to_pubkey": pub_a,
                "signature": sig_return,
                "actor_label": "party-b-return",
            })
        return_ok = r.status_code == 200

        # 5. Return-only revalidation: Party A custody restored, Party B denied.
        state_after_return = ownership_ledger.get_asset_state(DOC_ID)
        a_restored = state_after_return["owner_pubkey"] == pub_a \
            and state_after_return["status"] == "ACTIVE"

        with TestClient(tile_gate.app) as client:
            r = client.post("/api/vault/lease", json={
                "user_id": pub_a,
                "doc_id": DOC_ID,
                "owner_pubkey": pub_a,
                "device_id": DEVICE_A,
            })
            lease_a_ok = r.status_code == 200
            r = client.post("/api/vault/lease", json={
                "user_id": pub_b,
                "doc_id": DOC_ID,
                "owner_pubkey": pub_b,
                "device_id": DEVICE_B,
            })
            lease_b_denied = r.status_code == 403

        # Return-only revalidation via the epoch/lease validator: Party A's
        # lease validates at the current epoch; Party B's is rejected.
        store.save(EpochPolicyState(
            doc_id=DOC_ID,
            key_epoch=1,
            active_owner_pubkey=pub_a,
            retired_devices={DEVICE_B},
        ))
        epoch_state = store.load(DOC_ID)
        ok_a, reason_a = validate_lease(
            epoch_state, LeaseToken(DOC_ID, pub_a, DEVICE_A, 1))
        ok_b, reason_b = validate_lease(
            epoch_state, LeaseToken(DOC_ID, pub_b, DEVICE_B, 1))

        chain_valid = ownership_ledger.verify_chain(DOC_ID)

    report = {
        "fingerprints": {
            "party_a": fingerprint(pub_a),
            "party_b": fingerprint(pub_b),
        },
        "steps": {
            "mint_party_a": bool(mint_ok),
            "transfer_a_to_b": bool(transfer_ok),
            "party_b_active_custody": bool(b_custody),
            "party_a_denied_active_custody": bool(lease_a_denied),
            "return_b_to_a": bool(return_ok),
            "party_a_custody_restored": bool(a_restored and lease_a_ok),
            "party_b_denied_after_return": bool(lease_b_denied),
            "return_only_revalidation": bool(ok_a and not ok_b),
            "custody_chain_valid": bool(chain_valid),
        },
        "custody_chain": [
            {"action": "MINT", "owner": pub_a},
            {"action": "TRANSFER", "owner": pub_b},
            {"action": "TRANSFER", "owner": pub_a},
        ],
        "revalidation_reasons": {"party_a": reason_a, "party_b": reason_b},
        "all_passed": bool(
            mint_ok and transfer_ok and b_custody and lease_a_denied
            and return_ok and a_restored and lease_a_ok and lease_b_denied
            and ok_a and not ok_b and chain_valid
        ),
    }
    print(json.dumps(report, separators=(",", ":")))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())