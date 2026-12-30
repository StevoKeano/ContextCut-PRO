#!/usr/bin/env python3
"""Repeatable end-to-end pitch demo for ContextCut-PRO Vault.

Stages a temporary copy of seller.pdf, runs a signed MINT -> TRANSFER chain
against tile-gate.service on 127.0.0.1:8790, verifies chain_valid and SQLite
anchoring, and always removes the temporary PDF on exit.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import shutil
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, "/home/steve/contextcut")
import ownership_ledger  # noqa: E402
import tile_gate  # noqa: E402

BASE_URL = "http://127.0.0.1:8790"
LEDGER_DB = Path("/var/lib/contextcut/ownership_ledger.db")
PENDING_CHANGE = Path("/var/lib/contextcut/bsv_pending_change.json")


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def pub_b64(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    return b64(raw)


def post_json(path: str, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"{BASE_URL}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, json.loads(body or "{}")


def get_json(path: str) -> dict:
    with urllib.request.urlopen(f"{BASE_URL}{path}", timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def pause(interactive: bool, prompt: str) -> None:
    if interactive:
        input(f"\n[ENTER] {prompt} ")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--interactive", action="store_true", help="Pause between steps for live pitch narration.")
    parser.add_argument("--prefix", default="smoke-demo", help="doc_id prefix (excluded from prod rollups if smoke-*).")
    args = parser.parse_args()

    vault_dir = tile_gate._vault_dir().resolve()
    src_pdf = vault_dir / "seller.pdf"
    if not src_pdf.exists():
        print(f"ERROR: missing source PDF: {src_pdf}", file=sys.stderr)
        return 1

    doc_id = f"{args.prefix}-{int(time.time())}.pdf"
    tmp_pdf = vault_dir / doc_id
    shutil.copy2(src_pdf, tmp_pdf)

    try:
        sha256 = hashlib.sha256(tmp_pdf.read_bytes()).hexdigest()
        seller = Ed25519PrivateKey.generate()
        buyer = Ed25519PrivateKey.generate()
        seller_pub = pub_b64(seller)
        buyer_pub = pub_b64(buyer)

        print(f"=== ContextCut-PRO Vault Pitch Demo ===")
        print(f"Staged doc_id : {doc_id}")
        print(f"SHA-256       : {sha256}")
        print(f"Seller pubkey : {seller_pub}")
        print(f"Buyer pubkey  : {buyer_pub}")

        pause(args.interactive, "Step 1: MINT document ownership as Seller")
        mint_payload = ownership_ledger.build_sign_payload(doc_id, sha256, "MINT", seller_pub, None, "")
        code, mint_resp = post_json("/api/vault/ownership/mint", {
            "doc_id": doc_id,
            "doc_sha256": sha256,
            "owner_pubkey": seller_pub,
            "signature": b64(seller.sign(ownership_ledger.canonical_json(mint_payload).encode("utf-8"))),
        })
        print(f"MINT HTTP {code}: {mint_resp.get('status')} | tx_hash={mint_resp.get('tx', {}).get('tx_hash')}")
        if code != 200:
            print("Detail:", mint_resp)
            return 1

        prev_hash = mint_resp["tx"]["tx_hash"]

        pause(args.interactive, "Step 2: TRANSFER ownership from Seller -> Buyer")
        xfer_payload = ownership_ledger.build_sign_payload(doc_id, sha256, "TRANSFER", seller_pub, buyer_pub, prev_hash)
        code, xfer_resp = post_json("/api/vault/ownership/transfer", {
            "doc_id": doc_id,
            "doc_sha256": sha256,
            "from_pubkey": seller_pub,
            "to_pubkey": buyer_pub,
            "signature": b64(seller.sign(ownership_ledger.canonical_json(xfer_payload).encode("utf-8"))),
        })
        print(f"TRANSFER HTTP {code}: {xfer_resp.get('status')} | tx_hash={xfer_resp.get('tx', {}).get('tx_hash')}")
        if code != 200:
            print("Detail:", xfer_resp)
            return 1

        pause(args.interactive, "Step 3: Verify live API state, SQLite rows & pending change")
        state = get_json(f"/api/vault/ownership/{doc_id}")
        print(f"STATE: status={state.get('status')} | chain_valid={state.get('chain_valid')} | anchor={state.get('anchor_status')} ({state.get('anchor_txid')})")

        with sqlite3.connect(f"file:{LEDGER_DB}?mode=ro", uri=True) as con:
            rows = con.execute(
                "SELECT id, action, anchor_status, anchor_txid, anchor_error, ts_utc "
                "FROM ownership_tx WHERE doc_id = ? ORDER BY id",
                (doc_id,),
            ).fetchall()
        for row in rows:
            print("DB ROW:", row)

        if PENDING_CHANGE.exists():
            print("PENDING CHANGE:", PENDING_CHANGE.read_text(encoding="utf-8").strip())
        else:
            print("PENDING CHANGE: (none on disk)")

        return 0
    finally:
        tmp_pdf.unlink(missing_ok=True)
        print(f"Cleaned up temporary PDF: {tmp_pdf.name}")


if __name__ == "__main__":
    raise SystemExit(main())
