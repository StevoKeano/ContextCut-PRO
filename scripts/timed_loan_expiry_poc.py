#!/usr/bin/env python3
"""
timed_loan_expiry_poc.py — standalone proof-of-concept for a short-TTL timed
loan (lease) against tile_gate: issue a loan with a real wall-clock TTL,
verify access succeeds before expiry, sleep past expiry, verify access is
denied, and confirm the auto-return/expired audit event is recorded.

Runs entirely inside a tempfile.TemporaryDirectory() with isolated
CC_VAULT_DIR, CC_AUDIT_DB, CC_LEDGER_DB, CC_EPOCH_STORE_PATH,
CC_LEASE_SECRET, and CC_ANCHOR_BACKEND=noop. Never touches
/var/lib/contextcut/. Prints a compact JSON report and exits 0 only if
all_passed is True.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

import fitz  # noqa: E402
import jwt  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from epoch_store import EpochStore  # noqa: E402
from key_epoch_draft import EpochPolicyState  # noqa: E402

DOC_ID = "poc-timed-loan.pdf"
OWNER_PUB = "poc-owner-pub"
DEVICE_ID = "dev-poc-timed-loan-01"
LEASE_SECRET = "poc-timed-loan-secret-0123456789abcdef"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def make_pdf(path: Path) -> None:
    doc = fitz.open()
    try:
        page = doc.new_page()
        page.insert_text((72, 72), "timed loan expiry POC")
        doc.save(str(path))
    finally:
        doc.close()


def decode(token: str) -> dict:
    return jwt.decode(token, LEASE_SECRET, algorithms=["HS256"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ttl-seconds", type=int, default=2,
                        help="Wall-clock TTL for the timed loan (default 2)")
    args = parser.parse_args()
    ttl = max(1, args.ttl_seconds)

    timestamps: dict[str, str] = {}
    timestamps["started_utc"] = _now()

    with tempfile.TemporaryDirectory(prefix="cc-timed-loan-poc-") as tmp:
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
            # 1. Issue a short-TTL timed loan.
            r = client.post("/api/vault/lease", json={
                "user_id": OWNER_PUB,
                "doc_id": DOC_ID,
                "owner_pubkey": OWNER_PUB,
                "device_id": DEVICE_ID,
                "ttl": ttl,
            })
            ok = r.status_code == 200
            token = r.json().get("lease_token", "") if ok else ""
            payload = decode(token) if ok else {}
            ok = ok and payload.get("device_id") == DEVICE_ID \
                and payload.get("key_epoch") == 1 \
                and payload.get("exp", 0) - payload.get("iat", 0) == ttl
            timestamps["loan_issued_utc"] = _now()

            # 2. Access before expiry must succeed.
            r_pre = client.get(f"/api/vault/tile/{DOC_ID}/0",
                               headers={"Authorization": f"Bearer {token}"})
            pre_expiry_allowed = r_pre.status_code == 200 \
                and r_pre.headers.get("content-type") == "image/png"
            timestamps["pre_expiry_access_utc"] = _now()

            # 3. Sleep past real wall-clock expiry.
            time.sleep(ttl + 1.0)
            timestamps["post_expiry_access_utc"] = _now()

            # 4. Access after expiry must be denied (401/403 expired).
            r_post = client.get(f"/api/vault/tile/{DOC_ID}/0",
                                headers={"Authorization": f"Bearer {token}"})
            post_expiry_denied = r_post.status_code in (401, 403)

            # 5. Auto-return/expired audit event recorded for the session.
            con = sqlite3.connect(os.environ["CC_AUDIT_DB"])
            try:
                rows = con.execute(
                    "SELECT event, ts_utc FROM lease_log WHERE session_id = ?",
                    (payload.get("sid", ""),),
                ).fetchall()
            finally:
                con.close()
            events = [e for e, _ts in rows]
            lease_issued_and_served = (
                "LEASE_ISSUED" in events and "TILE_SERVED" in events
            )
            lease_expired_recorded = "LEASE_EXPIRED" in events

            # 6. Expired JWT signed with a wrong secret must be ignored:
            # 401 and zero LEASE_EXPIRED rows for the forged sid.
            forged_sid = uuid.uuid4().hex
            now = int(time.time())
            forged_token = jwt.encode(
                {
                    "sub": OWNER_PUB,
                    "doc": DOC_ID,
                    "sid": forged_sid,
                    "scope": "lease",
                    "iat": now - 120,
                    "exp": now - 60,
                },
                "wrong-secret-0123456789abcdef",
                algorithm="HS256",
            )
            r_forged = client.get(f"/api/vault/tile/{DOC_ID}/0",
                                  headers={"Authorization": f"Bearer {forged_token}"})
            con = sqlite3.connect(os.environ["CC_AUDIT_DB"])
            try:
                forged_rows = con.execute(
                    "SELECT COUNT(*) FROM lease_log WHERE session_id = ? "
                    "AND event = 'LEASE_EXPIRED'",
                    (forged_sid,),
                ).fetchone()
            finally:
                con.close()
            forged_expired_ignored = (
                r_forged.status_code == 401 and forged_rows[0] == 0
            )

            # 7. Second post-expiry GET with the same expired token must also
            # be denied 401, and LEASE_EXPIRED must stay deduped to exactly
            # one row per sid.
            r_post2 = client.get(f"/api/vault/tile/{DOC_ID}/0",
                                 headers={"Authorization": f"Bearer {token}"})
            post_expiry_denied_again = r_post2.status_code == 401
            con = sqlite3.connect(os.environ["CC_AUDIT_DB"])
            try:
                dedup_rows = con.execute(
                    "SELECT COUNT(*) FROM lease_log WHERE session_id = ? "
                    "AND event = 'LEASE_EXPIRED'",
                    (payload.get("sid", ""),),
                ).fetchone()
            finally:
                con.close()
            lease_expired_deduped = dedup_rows[0] == 1

    timestamps["finished_utc"] = _now()

    report = {
        "ttl_seconds": ttl,
        "timestamps": timestamps,
        "pre_expiry_allowed": bool(pre_expiry_allowed),
        "post_expiry_denied": bool(post_expiry_denied),
        "lease_issued_and_served": bool(lease_issued_and_served),
        "lease_expired_recorded": bool(lease_expired_recorded),
        "lease_expired_deduped": bool(lease_expired_deduped),
        "forged_expired_ignored": bool(forged_expired_ignored),
        "auto_return_implemented": False,
        "audit_events": events,
        "all_passed": bool(pre_expiry_allowed and post_expiry_denied
                           and lease_issued_and_served
                           and lease_expired_recorded
                           and lease_expired_deduped
                           and forged_expired_ignored and ok),
    }
    print(json.dumps(report, separators=(",", ":")))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())