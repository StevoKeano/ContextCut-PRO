"""Minimal stdlib-only BEEF envelope, ancestry, and Merkle-path verifier."""

from __future__ import annotations

import hashlib
import json
import struct
from dataclasses import dataclass
from typing import Any, Iterable

from gate_errors import GateError

BEEF_MAGIC_V1 = b"BEE1"
BEEF_MAGIC_V2 = b"BEE2"


@dataclass(frozen=True)
class BeefTxEntry:
    txid: str
    inputs: tuple[str, ...] = ()
    merkle_root: str | None = None
    merkle_path: tuple[tuple[str, str], ...] = ()  # ((sibling_hex, "L"|"R"), ...)


@dataclass(frozen=True)
class BeefVerificationResult:
    ok: bool
    subject_txid: str
    ancestry_count: int
    merkle_verified: bool
    code: str | None = None
    reason: str | None = None


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _verify_merkle_path(txid: str, path: Iterable[tuple[str, str]], expected_root: str) -> bool:
    cur = txid.lower()
    for sibling, side in path:
        sib = sibling.lower()
        if side == "L":
            pair = (sib + cur).encode("ascii")
        elif side == "R":
            pair = (cur + sib).encode("ascii")
        else:
            return False
        cur = _sha256_hex(pair)
    return cur == expected_root.lower()


def encode_beef_bundle(subject_txid: str, entries: list[BeefTxEntry], version: int = 1) -> bytes:
    """Encode a minimal framed BEEF test envelope: MAGIC(4) + LEN(4) + JSON."""
    magic = BEEF_MAGIC_V1 if version == 1 else BEEF_MAGIC_V2
    payload = json.dumps(
        {
            "version": version,
            "subject_txid": subject_txid,
            "txs": [
                {
                    "txid": e.txid,
                    "inputs": list(e.inputs),
                    "merkle_root": e.merkle_root,
                    "merkle_path": [list(step) for step in e.merkle_path],
                }
                for e in entries
            ],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    return magic + struct.pack(">I", len(payload)) + payload


def verify_tx_beef(
    raw_beef: bytes,
    *,
    expected_txid: str | None = None,
    expected_merkle_root: str | None = None,
    known_roots: set[str] | None = None,
    max_ancestry_depth: int = 64,
) -> BeefVerificationResult:
    """Fail-closed verifier for minimal BEEF bundles; raises GateError on defect."""
    if not isinstance(raw_beef, (bytes, bytearray)) or len(raw_beef) < 8:
        raise GateError("E08", "BEEF payload too short or invalid type", stage="verify_beef")

    magic = bytes(raw_beef[:4])
    if magic not in (BEEF_MAGIC_V1, BEEF_MAGIC_V2):
        raise GateError("E08", "Unsupported or corrupted BEEF magic header", stage="verify_beef")

    (declared_len,) = struct.unpack(">I", raw_beef[4:8])
    body = bytes(raw_beef[8:])
    if len(body) != declared_len:
        raise GateError("E08", "Truncated or trailing BEEF frame length", stage="verify_beef")

    try:
        doc: dict[str, Any] = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GateError("E08", "Malformed BEEF JSON body", stage="verify_beef") from exc

    subject_txid = str(doc.get("subject_txid") or "").lower()
    raw_txs = doc.get("txs")
    if not subject_txid or not isinstance(raw_txs, list) or not raw_txs:
        raise GateError("E08", "BEEF missing subject_txid or tx entries", stage="verify_beef")

    if expected_txid and subject_txid != expected_txid.lower():
        raise GateError("E08", "BEEF subject_txid does not match expected_txid", stage="verify_beef")

    by_txid: dict[str, BeefTxEntry] = {}
    for item in raw_txs:
        if not isinstance(item, dict) or not item.get("txid"):
            raise GateError("E08", "Invalid tx entry in BEEF bundle", stage="verify_beef")
        txid = str(item["txid"]).lower()
        inputs = tuple(str(p).lower() for p in (item.get("inputs") or ()))
        root = str(item["merkle_root"]).lower() if item.get("merkle_root") else None
        raw_path = item.get("merkle_path") or ()
        path = tuple((str(step[0]), str(step[1])) for step in raw_path if len(step) == 2)
        by_txid[txid] = BeefTxEntry(txid=txid, inputs=inputs, merkle_root=root, merkle_path=path)

    if subject_txid not in by_txid:
        raise GateError("E08", "Subject txid missing from BEEF bundle", stage="verify_beef")

    roots = {r.lower() for r in (known_roots or ())}
    if expected_merkle_root:
        roots.add(expected_merkle_root.lower())

    visiting: set[str] = set()
    visited: set[str] = set()

    def walk(txid: str, depth: int) -> None:
        if depth > max_ancestry_depth:
            raise GateError("E08", "BEEF ancestry exceeds max depth", stage="verify_beef")
        if txid in visiting:
            raise GateError("E08", "Cyclic parent reference in BEEF ancestry", stage="verify_beef")
        if txid in visited:
            return
        entry = by_txid.get(txid)
        if entry is None:
            raise GateError("E08", f"Missing parent txid in BEEF ancestry: {txid}", stage="verify_beef")
        visiting.add(txid)
        for parent in entry.inputs:
            if parent not in by_txid and parent not in roots:
                raise GateError("E08", f"Unresolved parent txid: {parent}", stage="verify_beef")
            if parent in by_txid:
                walk(parent, depth + 1)
        visiting.remove(txid)
        visited.add(txid)

    walk(subject_txid, 0)
    subject = by_txid[subject_txid]

    merkle_verified = False
    if subject.merkle_root or expected_merkle_root:
        target_root = (expected_merkle_root or subject.merkle_root or "").lower()
        if subject.merkle_root and expected_merkle_root and subject.merkle_root != expected_merkle_root.lower():
            raise GateError("E08", "BEEF merkle_root mismatch", stage="verify_beef")
        if not _verify_merkle_path(subject.txid, subject.merkle_path, target_root):
            raise GateError("E08", "BEEF Merkle path verification failed", stage="verify_beef")
        merkle_verified = True

    return BeefVerificationResult(
        ok=True,
        subject_txid=subject_txid,
        ancestry_count=len(visited),
        merkle_verified=merkle_verified,
    )
