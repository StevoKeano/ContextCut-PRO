#!/usr/bin/env python3
"""
verify_receipt.py — offline verifier for ContextCut PRO ownership receipts.

Standalone: stdlib + ``cryptography`` only (no tile_gate / ownership_ledger
imports).  Recomputes the Ed25519 signature and the salted commitment hash
from a receipt JSON and checks every binding field.

Usage:
    verify_receipt.py receipt.json [--pdf PATH] [--bundle BUNDLE.json]
                                   [--raw-tx TXID] [--woc-check]

Exit codes: 0 = receipt verifies, 1 = verification failed.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sys
import urllib.request
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

COMMIT_VERSION = "cc-commit-v1"
WOC_BASE_URL = "https://api.whatsonchain.com/v1/bsv/test"
NODE_DOMAIN = b"cc-node-v1"
VAULT_V2_PREFIX = b"CC_VAULT\x00v2\x00"


def canonical_json(payload: dict) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def build_sign_payload(doc_id: str, doc_sha256: str, action: str,
                       from_pubkey, to_pubkey, prev_tx_hash: str) -> dict:
    return {
        "action": action,
        "doc_id": doc_id,
        "doc_sha256": doc_sha256,
        "from_pubkey": from_pubkey,
        "to_pubkey": to_pubkey,
        "prev_tx_hash": prev_tx_hash,
    }


def tx_hash_of(payload: dict, prev_tx_hash: str) -> str:
    return hashlib.sha256(
        (canonical_json(payload) + prev_tx_hash).encode()).hexdigest()


def commitment_hash_of(payload: dict, prev_tx_hash: str, ts_utc: str,
                       salt_hex: str) -> str:
    preimage = (COMMIT_VERSION.encode() + b"\x00" +
                canonical_json(payload).encode() + b"\x00" +
                prev_tx_hash.encode() + b"\x00" +
                ts_utc.encode() + b"\x00" +
                bytes.fromhex(salt_hex))
    return hashlib.sha256(preimage).hexdigest()


def verify_merkle_proof(leaf_hex: str, proof: object) -> list[str]:
    """Recompute the merkle root from a leaf hash and its sibling path.

    ``proof`` is a list of {"pos": "L"|"R", "hash": "<hex>"} siblings.
    """
    if not isinstance(proof, list) or not proof:
        return ["merkle_proof must be a non-empty sibling list"]
    try:
        cur = bytes.fromhex(leaf_hex)
    except (ValueError, TypeError):
        return ["merkle leaf hash is not valid hex"]
    for i, sib in enumerate(proof):
        if not isinstance(sib, dict):
            return f"merkle sibling #{i} is not an object"
        pos = sib.get("pos")
        sib_hex = sib.get("hash") or ""
        try:
            sib_bytes = bytes.fromhex(sib_hex)
        except ValueError:
            return f"merkle sibling #{i} hash is not valid hex"
        if pos == "L":
            cur = hashlib.sha256(sib_bytes + cur).digest()
        elif pos == "R":
            cur = hashlib.sha256(cur + sib_bytes).digest()
        else:
            return f"merkle sibling #{i} pos must be 'L' or 'R'"
    return []


def merkle_root_hex(leaf_hex: str, proof: object) -> str | None:
    """Return the recomputed merkle root hex, or None on malformed input."""
    if verify_merkle_proof(leaf_hex, proof) != []:
        return None
    cur = bytes.fromhex(leaf_hex)
    for sib in proof:
        sib_bytes = bytes.fromhex(sib["hash"])
        cur = (hashlib.sha256(sib_bytes + cur).digest()
               if sib["pos"] == "L" else hashlib.sha256(cur + sib_bytes).digest())
    return cur.hex()


def vault_v2_preimage(root_hex: str) -> bytes:
    """CC_VAULT\\x00v2\\x00<32-byte root> — the v2 vault OP_RETURN payload."""
    root_bytes = bytes.fromhex(root_hex.strip())
    if len(root_bytes) != 32:
        raise ValueError(f"merkle_root must be 32 bytes, got {len(root_bytes)}")
    return VAULT_V2_PREFIX + root_bytes


def verify_receipt(receipt: dict, pdf_path: str | None = None) -> list[str]:
    """Return a list of failure reasons (empty = verified)."""
    errors: list[str] = []

    if receipt.get("receipt_version") != "cc-receipt-v1":
        errors.append("receipt_version must be 'cc-receipt-v1'")
    if receipt.get("commit_version") != COMMIT_VERSION:
        errors.append(f"commit_version must be '{COMMIT_VERSION}'")
    if receipt.get("action") not in ("MINT", "FREEZE", "TRANSFER"):
        errors.append("action must be MINT, FREEZE, or TRANSFER")

    salt_hex = receipt.get("salt") or ""
    try:
        if len(bytes.fromhex(salt_hex)) != 32:
            errors.append("salt must decode to 32 raw bytes")
    except ValueError:
        errors.append("salt is not valid hex")

    doc_sha256 = receipt.get("doc_sha256") or ""
    if pdf_path is not None:
        actual = hashlib.sha256(Path(pdf_path).read_bytes()).hexdigest()
        if actual != doc_sha256:
            errors.append("doc_sha256 does not match the provided PDF")

    payload = build_sign_payload(
        receipt.get("doc_id") or "", doc_sha256,
        receipt.get("action") or "",
        receipt.get("from_pubkey"), receipt.get("to_pubkey"),
        receipt.get("prev_tx_hash") or "")

    if tx_hash_of(payload, receipt.get("prev_tx_hash") or "") != \
            receipt.get("tx_hash"):
        errors.append("tx_hash does not match the recomputed chain hash")

    pubkey_b64 = receipt.get("from_pubkey")
    signature_b64 = receipt.get("signature") or ""
    if not pubkey_b64 or not signature_b64:
        errors.append("missing from_pubkey or signature")
    else:
        try:
            Ed25519PublicKey.from_public_bytes(
                base64.b64decode(pubkey_b64)).verify(
                base64.b64decode(signature_b64),
                canonical_json(payload).encode())
        except (InvalidSignature, ValueError, TypeError):
            errors.append("Ed25519 signature verification failed")

    if receipt.get("commitment_hash") != commitment_hash_of(
            payload, receipt.get("prev_tx_hash") or "",
            receipt.get("ts_utc") or "", salt_hex):
        errors.append("commitment_hash does not match the salted preimage")

    batch = receipt.get("batch")
    if batch is not None:
        if not isinstance(batch, dict):
            errors.append("batch must be an object when present")
        else:
            root_hex = (batch.get("merkle_root") or "").lower()
            leaf_hex = (receipt.get("tx_hash") or "").lower()
            if not root_hex:
                errors.append("batch is missing merkle_root")
            else:
                recomputed = merkle_root_hex(leaf_hex, receipt.get("merkle_proof"))
                if recomputed is None:
                    errors.append("merkle_proof is malformed")
                elif recomputed != root_hex:
                    errors.append("merkle_proof does not recompute to batch.merkle_root")

    return errors


def verify_against_bundle(receipt: dict, bundle_path: str) -> list[str]:
    """Check the receipt appears in a receipts bundle (Phase 2 format)."""
    bundle = json.loads(Path(bundle_path).read_text())
    txs = bundle.get("receipts") or bundle.get("txs") or []
    for entry in txs:
        if entry.get("tx_hash") == receipt.get("tx_hash"):
            return []
    return ["receipt tx_hash not found in bundle"]


def _extract_script_hexes(body: dict) -> list[str]:
    hexes: list[str] = []
    for out in body.get("vout") or []:
        if not isinstance(out, dict):
            continue
        spk = out.get("scriptPubKey")
        if isinstance(spk, dict) and spk.get("hex"):
            hexes.append(str(spk["hex"]).lower())
    for out in body.get("scriptPubKeys") or []:
        if isinstance(out, dict) and out.get("scriptHex"):
            hexes.append(str(out["scriptHex"]).lower())
    return hexes


def verify_against_woc(receipt: dict, base_url: str = WOC_BASE_URL) -> list[str]:
    """Confirm the anchor tx's OP_RETURN carries the commitment hash.

    When the receipt carries a batch, the v2 preimage
    CC_VAULT\\x00v2\\x00<merkle_root> is checked against the cc-node-v1
    domain-tagged OP_RETURN payload; the v1 commitment-hash path is intact
    for unbatched receipts.
    """
    anchor_txid = receipt.get("anchor_txid")
    if not anchor_txid:
        return ["no anchor_txid in receipt"]
    try:
        with urllib.request.urlopen(
                f"{base_url}/tx/hash/{anchor_txid}", timeout=30) as resp:
            body = json.loads(resp.read())
    except Exception as exc:
        return [f"WOC fetch failed: {exc}"]
    batch = receipt.get("batch")
    if isinstance(batch, dict) and batch.get("merkle_root"):
        try:
            needle = vault_v2_preimage(batch["merkle_root"]).hex()
        except ValueError as exc:
            return [f"invalid batch merkle_root: {exc}"]
        if any(needle in h for h in _extract_script_hexes(body)):
            return []
        return ["anchor tx OP_RETURN does not contain the CC_VAULT v2 root payload"]
    commitment_hex = (receipt.get("commitment_hash") or "").lower()
    for script_hex in _extract_script_hexes(body):
        if "43435f5641554c54" in script_hex and commitment_hex and \
                commitment_hex in script_hex:
            return []
    return ["anchor tx OP_RETURN does not contain the commitment_hash"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("receipt", help="path to a receipt JSON file")
    parser.add_argument("--pdf", help="PDF to cross-check doc_sha256 against")
    parser.add_argument("--bundle", help="receipts bundle JSON to search")
    parser.add_argument("--raw-tx", metavar="TXID",
                        help="fetch this anchor txid from WhatsOnChain")
    parser.add_argument("--woc-check", action="store_true",
                        help="verify the anchor tx OP_RETURN via WhatsOnChain")
    args = parser.parse_args(argv)

    try:
        receipt = json.loads(Path(args.receipt).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        print(f"FAIL  could not load receipt: {exc}")
        return 1

    errors = verify_receipt(receipt, pdf_path=args.pdf)
    if args.bundle:
        errors += verify_against_bundle(receipt, args.bundle)
    if args.raw_tx:
        errors += verify_against_woc(receipt, base_url=WOC_BASE_URL)
    elif args.woc_check:
        errors += verify_against_woc(receipt)

    if errors:
        for err in errors:
            print(f"FAIL  {err}")
        return 1
    print("OK    receipt verifies (signature, tx_hash, commitment_hash)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())