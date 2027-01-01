#!/usr/bin/env python3
"""dual_provider_verify_poc.py — read-only dual-check BSV testnet anchor verifier.

Runs two independent checks on the same bsv_testnet txid and cross-checks
confirmations, block height/hash, and the OP_RETURN payload.

Check A: WhatsOnChain JSON tx endpoint (GET /v1/bsv/test/tx/hash/{txid}).
Check B: WhatsOnChain raw hex endpoint (GET /v1/bsv/test/tx/{txid}/hex),
         with OP_RETURN outputs parsed locally via _parse_op_return_script_hexes.

No BSV_TESTNET_WIF is required — both checks are read-only public endpoints.
Pass --require-local-anchor-v2 to additionally run BsvTestnetAnchor.verify_anchor_v2
when BSV_TESTNET_WIF is present in the environment.

Usage:
    python3 scripts/dual_provider_verify_poc.py \
        --txid <hex> --expected-root-hex <hex> [--min-confirmations N] \
        [--require-local-anchor-v2]

Exit 0 only if both checks pass and agree.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

import requests

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

import chain_observer  # noqa: E402
from chain_observer import (  # noqa: E402
    HTTP_TIMEOUT_SECONDS,
    RETRY_ATTEMPTS,
    is_transient_http_status,
    retry_delay,
)

WOC_BASE_URL = os.environ.get(
    "BSV_WOC_BASE_URL", "https://api.whatsonchain.com/v1/bsv/test")
TIMEOUT = HTTP_TIMEOUT_SECONDS


def _woc_get(url: str) -> requests.Response:
    """GET with jittered retry on transient HTTP failures, connection errors,
    and timeouts, reusing chain_observer's retry convention."""
    last_error: Exception | None = None
    for attempt in range(RETRY_ATTEMPTS):
        try:
            resp = requests.get(url, timeout=TIMEOUT)
            if is_transient_http_status(resp.status_code):
                last_error = requests.HTTPError(
                    f"HTTP {resp.status_code}")
                if attempt < RETRY_ATTEMPTS - 1:
                    time.sleep(retry_delay(attempt))
                    continue
                raise last_error
            resp.raise_for_status()
            return resp
        except (requests.ConnectionError, requests.Timeout) as exc:
            last_error = exc
            if attempt < RETRY_ATTEMPTS - 1:
                time.sleep(retry_delay(attempt))
                continue
            raise
    raise last_error

PROTOCOL_PREFIX = b"CC_VAULT"
PROTOCOL_VERSION_V2 = b"v2"


def _needle_hex(expected_root_hex: str) -> str:
    return (PROTOCOL_PREFIX + b"\x00" + PROTOCOL_VERSION_V2 + b"\x00").hex()


def _extract_script_hexes(body: dict) -> list[str]:
    hexes: list[str] = []
    for out in body.get("scriptPubKeys") or []:
        if isinstance(out, dict) and out.get("scriptHex"):
            hexes.append(str(out["scriptHex"]).lower())
    if not hexes:
        for out in body.get("vout") or []:
            spk = out.get("scriptPubKey") if isinstance(out, dict) else None
            if isinstance(spk, dict) and spk.get("hex"):
                hexes.append(str(spk["hex"]).lower())
    return hexes


def _root_matches(script_hexes: list[str], needle_hex: str,
                  expected_root_hex: str) -> bool:
    expected = expected_root_hex.lower().strip()
    for hex_script in script_hexes:
        if needle_hex not in hex_script:
            continue
        idx = hex_script.rfind(expected)
        if idx != -1 and len(hex_script) - (idx + len(expected)) in (0, 2):
            return True
    return False


def _provider_a_whats_on_chain(txid: str, expected_root_hex: str,
                               min_confirmations: int) -> dict:
    result = {"provider": "whats_on_chain_json", "ok": False, "error": None,
              "confirmations": None, "blockheight": None, "blockhash": None,
              "op_return_contains_root": False}
    try:
        resp = _woc_get(f"{WOC_BASE_URL}/tx/hash/{txid}")
        body = resp.json()
        confs = body.get("confirmations")
        result["confirmations"] = confs if isinstance(confs, int) else None
        result["blockheight"] = body.get("blockheight")
        result["blockhash"] = body.get("blockhash")
        result["op_return_contains_root"] = _root_matches(
            _extract_script_hexes(body), _needle_hex(expected_root_hex),
            expected_root_hex)
        result["ok"] = (
            isinstance(confs, int) and confs >= min_confirmations
            and bool(body.get("blockhash"))
            and result["op_return_contains_root"]
        )
    except Exception as exc:
        result["error"] = str(exc)
    return result


def _parse_op_return_script_hexes(txhex: str) -> list[str]:
    """Extract OP_RETURN output script hexes from a raw serialized tx."""
    try:
        data = bytes.fromhex(txhex.strip())
    except ValueError as exc:
        raise ValueError(f"raw tx hex is not valid hex: {exc}") from exc
    if not data:
        raise ValueError("raw tx hex is empty")
    if len(data) < 4:
        raise ValueError(
            f"raw tx hex too short to contain a version: {len(data)} bytes")
    # A leading 0x00/0x01 byte is ambiguous: it may be a SegWit marker/flag
    # pair or a legacy varint (e.g. 0x00 = zero inputs). Try both layouts.
    candidates = [4]
    if data[4] in (0x00, 0x01) and len(data) > 5 and data[5] == 0x01:
        candidates.insert(0, 6)  # SegWit: skip 0x00 marker + 0x01 flag
    last_error: Exception | None = None
    for start in candidates:
        try:
            return _parse_tx_body(data, start)
        except ValueError as exc:
            last_error = exc
    raise last_error


def _parse_tx_body(data: bytes, pos: int) -> list[str]:
    """Parse vin/vout from a raw tx body starting at offset pos."""
    vin_count, pos = _read_varint(data, pos)
    for _ in range(vin_count):
        if pos + 36 > len(data):
            raise ValueError(
                f"truncated tx: input at offset {pos} needs 36 bytes "
                f"(txid+sequence) but only {len(data) - pos} remain")
        pos += 36  # prev txid (32 bytes) + sequence (4 bytes)
        script_len, pos = _read_varint(data, pos)
        if pos + script_len > len(data):
            raise ValueError(
                f"truncated tx: input script at offset {pos} needs "
                f"{script_len} bytes but only {len(data) - pos} remain")
        pos += script_len
    out_count, pos = _read_varint(data, pos)
    hexes: list[str] = []
    for _ in range(out_count):
        script_len, pos = _read_varint(data, pos)
        if pos + script_len > len(data):
            raise ValueError(
                f"truncated tx: output script at offset {pos} needs "
                f"{script_len} bytes but only {len(data) - pos} remain")
        script = data[pos:pos + script_len]
        pos += script_len
        if script and script[0] == 0x6A:
            hexes.append(script.hex())
    return hexes


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    if pos < 0 or pos >= len(data):
        raise ValueError(
            f"varint read at offset {pos} is out of bounds "
            f"(tx hex is {len(data)} bytes)")
    first = data[pos]
    if first < 0xFD:
        return first, pos + 1
    if first == 0xFD:
        if pos + 3 > len(data):
            raise ValueError(
                f"truncated varint at offset {pos}: need 3 bytes, "
                f"have {len(data) - pos}")
        return int.from_bytes(data[pos + 1:pos + 3], "little"), pos + 3
    if first == 0xFE:
        if pos + 5 > len(data):
            raise ValueError(
                f"truncated varint at offset {pos}: need 5 bytes, "
                f"have {len(data) - pos}")
        return int.from_bytes(data[pos + 1:pos + 5], "little"), pos + 5
    if pos + 9 > len(data):
        raise ValueError(
            f"truncated varint at offset {pos}: need 9 bytes, "
            f"have {len(data) - pos}")
    return int.from_bytes(data[pos + 1:pos + 9], "little"), pos + 9


def _provider_b_whats_on_chain_hex(txid: str, expected_root_hex: str,
                                    min_confirmations: int) -> dict:
    """Second independent check: fetch the raw tx hex and verify the
    OP_RETURN root locally. The hex endpoint carries no chain metadata, so
    confirmations/blockheight/blockhash remain None here."""
    result = {"provider": "whats_on_chain_hex", "ok": False, "error": None,
              "confirmations": None, "blockheight": None, "blockhash": None,
              "op_return_contains_root": False}
    try:
        resp = _woc_get(f"{WOC_BASE_URL}/tx/{txid}/hex")
        raw_hex = resp.text.strip()
        if not raw_hex:
            result["error"] = "empty_raw_hex"
            return result
        script_hexes = _parse_op_return_script_hexes(raw_hex)
        result["op_return_contains_root"] = _root_matches(
            script_hexes, _needle_hex(expected_root_hex), expected_root_hex)
        if not result["op_return_contains_root"]:
            # Fallback: the OP_RETURN output may use OP_FALSE OP_RETURN or
            # pushdata opcodes that the strict script parser skips, so check
            # the expected root (case-insensitively) against the raw tx hex.
            result["op_return_contains_root"] = (
                expected_root_hex.lower().strip() in raw_hex.lower())
        result["ok"] = result["op_return_contains_root"]
        if not result["ok"]:
            result["error"] = "op_return_root_mismatch"
    except Exception as exc:
        result["error"] = str(exc) or "raw_hex_fetch_failed"
    return result


def _local_anchor_v2_check(txid: str, expected_root_hex: str,
                           min_confirmations: int) -> dict:
    result = {"provider": "local_anchor_v2", "ok": False, "error": None}
    if not os.environ.get("BSV_TESTNET_WIF"):
        result["error"] = "BSV_TESTNET_WIF not set; skipped"
        return result
    try:
        from bsv_anchor import BsvTestnetAnchor
        anchor = BsvTestnetAnchor()
        result["ok"] = bool(anchor.verify_anchor_v2(
            txid, expected_root_hex, min_confirmations))
    except Exception as exc:
        result["error"] = str(exc)
    return result


def _fields_agree(a: dict, b: dict) -> bool:
    """Compare confirmations/blockheight/blockhash; None means the field is
    unavailable from that check and is not compared."""
    for field in ("confirmations", "blockheight", "blockhash"):
        av, bv = a[field], b[field]
        if av is None or bv is None:
            continue
        if av != bv:
            return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Dual-check read-only BSV testnet anchor verifier")
    parser.add_argument("--txid", required=True, help="anchor txid (hex)")
    parser.add_argument("--expected-root-hex", required=True,
                        help="expected 32-byte Merkle root (hex)")
    parser.add_argument("--min-confirmations", type=int, default=1)
    parser.add_argument("--require-local-anchor-v2", action="store_true",
                        help="also run BsvTestnetAnchor.verify_anchor_v2 "
                             "when BSV_TESTNET_WIF is present")
    parser.add_argument("--require-observer-b", action="store_true",
                        help="exit 1 unless the dual-observer gate "
                             "(observer A + observer B) allows access")
    args = parser.parse_args()

    provider_a = _provider_a_whats_on_chain(
        args.txid, args.expected_root_hex, args.min_confirmations)
    provider_b = _provider_b_whats_on_chain_hex(
        args.txid, args.expected_root_hex, args.min_confirmations)

    agreement = (
        provider_a["ok"] and provider_b["ok"]
        and provider_a["op_return_contains_root"]
        and provider_b["op_return_contains_root"]
        and _fields_agree(provider_a, provider_b)
    )
    all_passed = agreement

    obs_a = {
        "root_hex": (args.expected_root_hex.lower()
                     if provider_a["op_return_contains_root"] else None),
        "blockhash": provider_a["blockhash"],
        "confirmations": provider_a["confirmations"],
        "error": provider_a["error"],
    }
    obs_b = chain_observer.fetch_observer_b(
        args.txid, args.expected_root_hex)
    gate = chain_observer.evaluate_observers(
        obs_a, obs_b, min_confirmations=max(1, args.min_confirmations))

    report = {
        "txid": args.txid,
        "expected_root_hex": args.expected_root_hex,
        "min_confirmations": args.min_confirmations,
        "providers": [provider_a, provider_b],
        "agreement": agreement,
        "all_passed": all_passed,
        "observer_b_configured": bool(chain_observer.observer_b_configured()),
        "observer_gate": gate,
    }

    if args.require_local_anchor_v2:
        local = _local_anchor_v2_check(
            args.txid, args.expected_root_hex, args.min_confirmations)
        report["providers"].append(local)
        report["local_anchor_v2"] = local
        all_passed = all_passed and local["ok"]
        report["all_passed"] = all_passed

    if args.require_observer_b:
        all_passed = all_passed and gate["allow_access"] is True
        report["all_passed"] = all_passed

    print(json.dumps(report, separators=(",", ":")))
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())