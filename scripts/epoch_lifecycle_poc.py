#!/usr/bin/env python3
"""
epoch_lifecycle_poc.py — end-to-end epoch lifecycle proof-of-concept for
tile_gate: lease issue -> renew -> epoch bump (STALE_EPOCH) -> reissue ->
device retirement (DEVICE_RETIRED) -> explicit close.

Runs entirely inside a tempfile.TemporaryDirectory() with isolated
CC_VAULT_DIR, CC_AUDIT_DB, CC_LEDGER_DB, CC_EPOCH_STORE_PATH,
CC_LEASE_SECRET, and CC_ANCHOR_BACKEND=noop. Never touches
/var/lib/contextcut/. Prints a compact JSON report and exits 0 only if
every phase matches.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

import fitz  # noqa: E402
import jwt  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from epoch_store import EpochStore  # noqa: E402
from key_epoch_draft import EpochPolicyState  # noqa: E402

DOC_ID = "poc-lifecycle-check.pdf"
OWNER_PUB = "poc-owner-pub"
DEVICE_ID = "dev-poc-lifecycle-01"
LEASE_SECRET = "poc-lifecycle-secret-0123456789abcdef"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _phase(name: str, passed: bool, detail: str = "") -> dict:
    return {"phase": name, "ts_utc": _now(), "pass": bool(passed),
            "detail": detail}


def make_pdf(path: Path) -> None:
    doc = fitz.open()
    try:
        page = doc.new_page()
        page.insert_text((72, 72), "epoch lifecycle POC")
        doc.save(str(path))
    finally:
        doc.close()


def decode(token: str) -> dict:
    return jwt.decode(token, LEASE_SECRET, algorithms=["HS256"])


def main() -> int:
    phases: list[dict] = []

    with tempfile.TemporaryDirectory(prefix="cc-epoch-lifecycle-poc-") as tmp:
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

        store = EpochStore(os.environ["CC_EPOCH_STORE_PATH"])
        store.save(EpochPolicyState(
            doc_id=DOC_ID,
            key_epoch=1,
            active_owner_pubkey=OWNER_PUB,
            retired_devices=set(),
        ))

        with TestClient(tile_gate.app) as client:
            # ISSUED: lease + tile 200 at key_epoch=1.
            r = client.post("/api/vault/lease", json={
                "user_id": OWNER_PUB,
                "doc_id": DOC_ID,
                "owner_pubkey": OWNER_PUB,
                "device_id": DEVICE_ID,
            })
            ok = r.status_code == 200
            token_e1 = r.json().get("lease_token", "") if ok else ""
            payload = decode(token_e1) if ok else {}
            ok = ok and payload.get("device_id") == DEVICE_ID \
                and payload.get("key_epoch") == 1
            r = client.get(f"/api/vault/tile/{DOC_ID}/0",
                           headers={"Authorization": f"Bearer {token_e1}"})
            phases.append(_phase(
                "ISSUED",
                ok and r.status_code == 200
                and r.headers.get("content-type") == "image/png",
                f"lease_status=200 tile_status={r.status_code}",
            ))

            # RENEWED: renew 200 preserving device_id and key_epoch.
            r = client.post("/api/vault/lease/renew",
                            headers={"Authorization": f"Bearer {token_e1}"})
            ok = r.status_code == 200
            payload = decode(r.json()["lease_token"]) if ok else {}
            phases.append(_phase(
                "RENEWED",
                ok and payload.get("device_id") == DEVICE_ID
                and payload.get("key_epoch") == 1,
                f"status={r.status_code}",
            ))

            # BUMPED_403: epoch -> 2, tile/renew return 403 STALE_EPOCH.
            state = store.load(DOC_ID)
            state.key_epoch = 2
            store.save(state)
            r_tile = client.get(f"/api/vault/tile/{DOC_ID}/0",
                                headers={"Authorization": f"Bearer {token_e1}"})
            r_renew = client.post("/api/vault/lease/renew",
                                  headers={"Authorization": f"Bearer {token_e1}"})
            phases.append(_phase(
                "BUMPED_403",
                r_tile.status_code == 403
                and r_tile.json().get("error") == "STALE_EPOCH"
                and r_renew.status_code == 403
                and r_renew.json().get("error") == "STALE_EPOCH",
                f"tile={r_tile.status_code} renew={r_renew.status_code}",
            ))

            # REISSUED: new lease + tile 200 at key_epoch=2.
            r = client.post("/api/vault/lease", json={
                "user_id": OWNER_PUB,
                "doc_id": DOC_ID,
                "owner_pubkey": OWNER_PUB,
                "device_id": DEVICE_ID,
            })
            ok = r.status_code == 200
            token_e2 = r.json().get("lease_token", "") if ok else ""
            ok = ok and decode(token_e2).get("key_epoch") == 2
            r = client.get(f"/api/vault/tile/{DOC_ID}/0",
                           headers={"Authorization": f"Bearer {token_e2}"})
            phases.append(_phase(
                "REISSUED",
                ok and r.status_code == 200
                and r.headers.get("content-type") == "image/png",
                f"lease_status=200 tile_status={r.status_code}",
            ))

            # RETIRED_403: device retired, tile/renew return 403 DEVICE_RETIRED.
            state = store.load(DOC_ID)
            state.retired_devices.add(DEVICE_ID)
            store.save(state)
            r_tile = client.get(f"/api/vault/tile/{DOC_ID}/0",
                                headers={"Authorization": f"Bearer {token_e2}"})
            r_renew = client.post("/api/vault/lease/renew",
                                  headers={"Authorization": f"Bearer {token_e2}"})
            phases.append(_phase(
                "RETIRED_403",
                r_tile.status_code == 403
                and r_tile.json().get("error") == "DEVICE_RETIRED"
                and r_renew.status_code == 403
                and r_renew.json().get("error") == "DEVICE_RETIRED",
                f"tile={r_tile.status_code} renew={r_renew.status_code}",
            ))

            # CLOSED: explicit terminal record via lease close.
            r = client.post("/api/vault/lease/close",
                            headers={"Authorization": f"Bearer {token_e2}"})
            ok = r.status_code == 200 and r.json().get("status") == "closed"
            phases.append(_phase(
                "CLOSED",
                ok,
                f"status={r.status_code} body={r.text[:120]}",
            ))

    all_passed = all(p["pass"] for p in phases)
    report = {"all_passed": all_passed, "phases": phases}
    print(json.dumps(report, separators=(",", ":")))
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())