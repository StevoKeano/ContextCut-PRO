#!/usr/bin/env python3
"""
adversarial_refusal_poc.py — standalone proof-of-concept for four adversarial
refusal cases against tile_gate + ownership_ledger:

  1. replay_denied: re-submitting a previously consumed (closed) lease session
     is rejected.
  2. rollback_denied: presenting a stale/prior epoch lease after epoch
     rotation is rejected.
  3. pending_transfer_hold: a non-owner (post-transfer) is refused fresh
     access rather than served last-writer-wins.
  4. retained_ciphertext_unusable: a revoked/former custodian with a retired
     device lease fails with DEVICE_RETIRED.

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
import jwt  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import ownership_ledger  # noqa: E402
from epoch_store import EpochStore  # noqa: E402
from key_epoch_draft import (  # noqa: E402
    EpochPolicyState,
    LeaseToken,
    rotate_key_epoch,
    validate_lease,
)

DOC_ID = "poc-adversarial-refusal.pdf"
LEASE_SECRET = "poc-adversarial-secret-0123456789abcdef"
OWNER_PUB = "poc-owner-pub"
FORMER_PUB = "poc-former-custodian-pub"
DEVICE_ID = "dev-poc-adversarial-01"
RETIRED_DEVICE_ID = "dev-poc-retired-01"


def make_pdf(path: Path) -> None:
    doc = fitz.open()
    try:
        page = doc.new_page()
        page.insert_text((72, 72), "adversarial refusal POC")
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


def decode(token: str) -> dict:
    return jwt.decode(token, LEASE_SECRET, algorithms=["HS256"])


def main() -> int:
    priv_a, pub_a = new_party()
    priv_b, pub_b = new_party()

    missing_symbols: list[str] = []
    for mod_name, symbols in (
        ("tile_gate", ("_lease_identity_ok", "_ownership_gate",
                       "_decode_token", "_issue_token")),
        ("ownership_ledger", ("mint", "transfer", "get_asset_state")),
        ("key_epoch_draft", ("validate_lease", "rotate_key_epoch")),
    ):
        try:
            mod = __import__(mod_name)
        except ImportError as exc:
            missing_symbols.append(f"{mod_name}: {exc}")
            continue
        for sym in symbols:
            if not hasattr(mod, sym):
                missing_symbols.append(f"{mod_name}.{sym}")

    with tempfile.TemporaryDirectory(prefix="cc-adversarial-poc-") as tmp:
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

        # Epoch state: epoch 1 active for Party A; Party B's device retired.
        store.save(EpochPolicyState(
            doc_id=DOC_ID,
            key_epoch=1,
            active_owner_pubkey=pub_a,
            retired_devices={RETIRED_DEVICE_ID},
        ))

        with TestClient(tile_gate.app) as client:
            # MINT — Party A issues the document to itself.
            sig_mint = sign_tx(priv_a, doc_sha256, "MINT", pub_a, None, "")
            r = client.post("/api/vault/ownership/mint", json={
                "doc_id": DOC_ID,
                "doc_sha256": doc_sha256,
                "owner_pubkey": pub_a,
                "signature": sig_mint,
                "actor_label": "party-a-issuer",
            })
            mint_ok = r.status_code == 200

            # Baseline lease for Party A (used for the replay case).
            r = client.post("/api/vault/lease", json={
                "user_id": pub_a,
                "doc_id": DOC_ID,
                "owner_pubkey": pub_a,
                "device_id": DEVICE_ID,
            })
            lease_a_ok = r.status_code == 200
            token_a = r.json().get("lease_token", "") if lease_a_ok else ""

            # 1. REPLAY DENIED — close (consume) the session, then re-use it.
            r = client.post("/api/vault/lease/close",
                            headers={"Authorization": f"Bearer {token_a}"})
            close_ok = r.status_code == 200
            r = client.get(f"/api/vault/tile/{DOC_ID}/0",
                           headers={"Authorization": f"Bearer {token_a}"})
            replay_denied = r.status_code in (401, 403)
            replay_code = r.status_code
            replay_reason = r.json().get("error", "") if replay_denied else ""

            # Fresh lease for the remaining cases.
            r = client.post("/api/vault/lease", json={
                "user_id": pub_a,
                "doc_id": DOC_ID,
                "owner_pubkey": pub_a,
                "device_id": DEVICE_ID,
            })
            lease_a2_ok = r.status_code == 200
            token_a2 = r.json().get("lease_token", "") if lease_a2_ok else ""

            # 2. ROLLBACK DENIED — stale epoch-1 lease after rotating to
            # epoch 2 with a new owner.
            state = EpochPolicyState(
                doc_id=DOC_ID,
                key_epoch=1,
                active_owner_pubkey=pub_a,
                retired_devices={RETIRED_DEVICE_ID},
            )
            state2 = rotate_key_epoch(state, 2, pub_b,
                                      retire_device_id=DEVICE_ID)
            store.save(state2)
            r = client.get(f"/api/vault/tile/{DOC_ID}/0",
                           headers={"Authorization": f"Bearer {token_a2}"})
            rollback_denied = r.status_code == 403
            rollback_code = r.status_code
            rollback_reason = r.json().get("error", "") if rollback_denied else ""

            # Direct validator cross-check: stale epoch lease rejected.
            ok_stale, reason_stale = validate_lease(
                state2, LeaseToken(DOC_ID, pub_a, DEVICE_ID, 1))

            # 3. PENDING TRANSFER HOLD — transfer custody A -> B, then a
            # non-owner (Party A) is refused fresh access (no last-writer-wins).
            prev_tx_hash = ownership_ledger.get_asset_state(DOC_ID)["latest_tx_hash"]
            sig_transfer = sign_tx(priv_a, doc_sha256, "TRANSFER", pub_a, pub_b,
                                   prev_tx_hash)
            r = client.post("/api/vault/ownership/transfer", json={
                "doc_id": DOC_ID,
                "doc_sha256": doc_sha256,
                "from_pubkey": pub_a,
                "to_pubkey": pub_b,
                "signature": sig_transfer,
                "actor_label": "party-a-loan",
            })
            transfer_ok = r.status_code == 200

            r = client.post("/api/vault/lease", json={
                "user_id": pub_a,
                "doc_id": DOC_ID,
                "owner_pubkey": pub_a,
                "device_id": DEVICE_ID,
            })
            hold_denied = r.status_code == 403
            hold_code = r.status_code
            hold_reason = r.json().get("error", "") if hold_denied else ""

            # 4. RETAINED CIPHERTEXT UNUSABLE — former custodian Party B with
            # a retired-device lease is refused with DEVICE_RETIRED.
            r = client.post("/api/vault/lease", json={
                "user_id": pub_b,
                "doc_id": DOC_ID,
                "owner_pubkey": pub_b,
                "device_id": RETIRED_DEVICE_ID,
            })
            lease_b_retired_ok = r.status_code == 200
            token_b = r.json().get("lease_token", "") if lease_b_retired_ok else ""

            r = client.get(f"/api/vault/tile/{DOC_ID}/0",
                           headers={"Authorization": f"Bearer {token_b}"})
            retired_denied = r.status_code == 403
            retired_code = r.status_code
            retired_reason = r.json().get("error", "") if retired_denied else ""

            # Direct validator cross-check: retired device lease rejected.
            ok_retired, reason_retired = validate_lease(
                state2, LeaseToken(DOC_ID, pub_b, RETIRED_DEVICE_ID, 2))

            chain_valid = ownership_ledger.verify_chain(DOC_ID)

    all_passed = bool(
        not missing_symbols
        and mint_ok and lease_a_ok and close_ok and replay_denied
        and lease_a2_ok and rollback_denied and not ok_stale
        and transfer_ok and hold_denied
        and lease_b_retired_ok and retired_denied and reason_retired == "DEVICE_RETIRED"
        and chain_valid
    )

    report = {
        "cases": {
            "replay_denied": {
                "passed": bool(replay_denied),
                "http_status": replay_code,
                "reason": replay_reason,
            },
            "rollback_denied": {
                "passed": bool(rollback_denied and not ok_stale),
                "http_status": rollback_code,
                "reason": rollback_reason,
                "validator_reason": reason_stale,
            },
            "pending_transfer_hold": {
                "passed": bool(hold_denied),
                "http_status": hold_code,
                "reason": hold_reason,
            },
            "retained_ciphertext_unusable": {
                "passed": bool(retired_denied and reason_retired == "DEVICE_RETIRED"),
                "http_status": retired_code,
                "reason": retired_reason,
                "validator_reason": reason_retired,
            },
        },
        "missing_symbols": missing_symbols,
        "custody_chain_valid": bool(chain_valid),
        "all_passed": all_passed,
    }
    print(json.dumps(report, separators=(",", ":")))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())