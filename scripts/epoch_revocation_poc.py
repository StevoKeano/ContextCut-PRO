#!/usr/bin/env python3
"""
epoch_revocation_poc.py — standalone proof-of-concept for the tile_gate
epoch/device revocation matrix.

Runs entirely against a tempfile.TemporaryDirectory(): isolated vault, audit
DB, ownership ledger, and CC_EPOCH_STORE_PATH. Never touches
/var/lib/contextcut/. Exits 0 only if every assertion passes.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

import fitz  # noqa: E402
import jwt  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from epoch_store import EpochStore  # noqa: E402
from key_epoch_draft import EpochPolicyState  # noqa: E402

DOC_ID = "poc-revocation-check.pdf"
OWNER_PUB = "poc-owner-pub"
DEVICE_ID = "dev-poc-01"
LEASE_SECRET = "poc-lease-secret-0123456789abcdef"

results: list[dict] = []


def record(step: str, passed: bool, detail: str = "") -> None:
    results.append({"step": step, "pass": bool(passed), "detail": detail})


def make_pdf(path: Path) -> None:
    doc = fitz.open()
    try:
        page = doc.new_page()
        page.insert_text((72, 72), "epoch revocation POC")
        doc.save(str(path))
    finally:
        doc.close()


def decode(token: str) -> dict:
    return jwt.decode(token, LEASE_SECRET, algorithms=["HS256"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-txid", type=str, default=None,
                        help="BSV testnet txid to verify via verify_anchor_v2")
    parser.add_argument("--expected-root-hex", type=str, default=None,
                        help="Expected 32-byte Merkle root (hex) for the anchor")
    parser.add_argument("--min-confirmations", type=int, default=1,
                        help="Minimum confirmations required for --verify-txid")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="cc-epoch-poc-") as tmp:
        tmp_path = Path(tmp)
        vault = tmp_path / "vault"
        vault.mkdir()
        make_pdf(vault / DOC_ID)

        os.environ["CC_VAULT_DIR"] = str(vault)
        os.environ["CC_AUDIT_DB"] = str(tmp_path / "lease_audit.db")
        os.environ["CC_LEDGER_DB"] = str(tmp_path / "ownership_ledger.db")
        os.environ["CC_EPOCH_STORE_PATH"] = str(tmp_path / "key_epochs.sqlite3")
        os.environ["CC_LEASE_SECRET"] = LEASE_SECRET

        import tile_gate  # imported after env is set

        store = EpochStore(os.environ["CC_EPOCH_STORE_PATH"])
        store.save(EpochPolicyState(
            doc_id=DOC_ID,
            key_epoch=1,
            active_owner_pubkey=OWNER_PUB,
            retired_devices=set(),
        ))

        with TestClient(tile_gate.app) as client:
            # 1. Valid lease at epoch=1 with device binding.
            r = client.post("/api/vault/lease", json={
                "user_id": OWNER_PUB,
                "doc_id": DOC_ID,
                "owner_pubkey": OWNER_PUB,
                "device_id": DEVICE_ID,
            })
            ok = r.status_code == 200
            payload = decode(r.json()["lease_token"]) if ok else {}
            record("lease_epoch1", ok and payload.get("device_id") == DEVICE_ID
                   and payload.get("key_epoch") == 1,
                   f"status={r.status_code}")
            token_e1 = r.json()["lease_token"] if ok else ""

            # 2. Renew preserves device_id and key_epoch.
            r = client.post("/api/vault/lease/renew",
                            headers={"Authorization": f"Bearer {token_e1}"})
            ok = r.status_code == 200
            payload = decode(r.json()["lease_token"]) if ok else {}
            record("renew_preserves_identity", ok and payload.get("device_id") == DEVICE_ID
                   and payload.get("key_epoch") == 1,
                   f"status={r.status_code}")

            # 3. Bump epoch to 2 -> old token is STALE_EPOCH.
            state = store.load(DOC_ID)
            state.key_epoch = 2
            store.save(state)
            r = client.get(f"/api/vault/tile/{DOC_ID}/0",
                           headers={"Authorization": f"Bearer {token_e1}"})
            record("stale_epoch_403", r.status_code == 403
                   and r.json().get("error") == "STALE_EPOCH",
                   f"status={r.status_code} body={r.text[:120]}")

            # 4. Fresh lease at epoch=2, then retire the device -> DEVICE_RETIRED.
            r = client.post("/api/vault/lease", json={
                "user_id": OWNER_PUB,
                "doc_id": DOC_ID,
                "owner_pubkey": OWNER_PUB,
                "device_id": DEVICE_ID,
            })
            ok = r.status_code == 200 and decode(r.json()["lease_token"]).get("key_epoch") == 2
            record("lease_epoch2", ok, f"status={r.status_code}")
            token_e2 = r.json()["lease_token"] if ok else ""

            state = store.load(DOC_ID)
            state.retired_devices.add(DEVICE_ID)
            store.save(state)
            r = client.get(f"/api/vault/tile/{DOC_ID}/0",
                           headers={"Authorization": f"Bearer {token_e2}"})
            record("device_retired_403", r.status_code == 403
                   and r.json().get("error") == "DEVICE_RETIRED",
                   f"status={r.status_code} body={r.text[:120]}")

            # 5. Legacy token without device_id/key_epoch still allowed.
            now = int(time.time())
            legacy = jwt.encode(
                {"sub": OWNER_PUB, "doc": DOC_ID, "sid": "poc-legacy-sid",
                 "scope": "lease", "iat": now, "exp": now + 15},
                LEASE_SECRET, algorithm="HS256",
            )
            r = client.get(f"/api/vault/tile/{DOC_ID}/0",
                           headers={"Authorization": f"Bearer {legacy}"})
            record("legacy_token_allowed", r.status_code == 200
                   and r.headers.get("content-type") == "image/png",
                   f"status={r.status_code}")

    all_passed = all(item["pass"] for item in results)
    report = {"all_passed": all_passed, "steps": results}

    if args.verify_txid:
        from bsv_anchor import BsvTestnetAnchor

        anchor = BsvTestnetAnchor()
        verified = anchor.verify_anchor_v2(
            args.verify_txid,
            expected_root_hex=args.expected_root_hex,
            min_confirmations=args.min_confirmations,
        )
        report["verify_anchor_v2"] = {
            "txid": args.verify_txid,
            "expected_root_hex": args.expected_root_hex,
            "min_confirmations": args.min_confirmations,
            "pass": bool(verified),
        }
        all_passed = all_passed and bool(verified)
        report["all_passed"] = all_passed

    print(json.dumps(report, indent=2))
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())
