#!/usr/bin/env python3
"""chain_observer.py — pure chain-observer module (Step 3A).

Stdlib only. No imports from scripts/. Provides:
  - evaluate_observers(): dual-observer consensus evaluation
  - retry_delay() / is_transient_http_status(): bsv_anchor retry convention
  - double_sha256(), verify_block_header_hash(), verify_merkle_branch(): SPV
  - observer_b_configured() / fetch_observer_b_stub(): fail-closed seam
"""

import hashlib
import hmac
import json
import os
import random
import time
import urllib.error
import urllib.request

HTTP_TIMEOUT_SECONDS = 30
RETRY_ATTEMPTS = 3
RETRY_BASE_SECONDS = 0.5
RETRY_JITTER_SECONDS = 0.25


def retry_delay(attempt: int) -> float:
    """Jittered exponential backoff matching bsv_anchor.py's convention."""
    return RETRY_BASE_SECONDS * (2 ** attempt) + random.uniform(
        0, RETRY_JITTER_SECONDS)


def is_transient_http_status(status: int) -> bool:
    return status == 429 or 500 <= status <= 599


def _norm_hex(value):
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value or None


def evaluate_observers(obs_a, obs_b, min_confirmations=1):
    """Pure consensus evaluation over two independent observer results.

    Returns {"state": ..., "status": ..., "allow_access": ...}.
    """
    if not isinstance(obs_a, dict) or not isinstance(obs_b, dict):
        return {"state": "observer_unavailable", "status": "STATE_UNCERTAIN",
                "allow_access": False}
    if obs_a.get("error") or obs_b.get("error"):
        return {"state": "observer_unavailable", "status": "STATE_UNCERTAIN",
                "allow_access": False}

    root_a = _norm_hex(obs_a.get("root_hex"))
    root_b = _norm_hex(obs_b.get("root_hex"))
    hash_a = _norm_hex(obs_a.get("blockhash"))
    hash_b = _norm_hex(obs_b.get("blockhash"))
    if root_a is None or root_b is None or hash_a is None or hash_b is None:
        return {"state": "observer_unavailable", "status": "STATE_UNCERTAIN",
                "allow_access": False}
    if root_a != root_b or hash_a != hash_b:
        return {"state": "disagreement", "status": "STATE_UNCERTAIN",
                "allow_access": False}

    conf_a = obs_a.get("confirmations")
    conf_b = obs_b.get("confirmations")
    if not isinstance(min_confirmations, int) or isinstance(min_confirmations, bool) \
            or not isinstance(conf_a, int) or isinstance(conf_a, bool) \
            or not isinstance(conf_b, int) or isinstance(conf_b, bool) \
            or conf_a < min_confirmations or conf_b < min_confirmations:
        return {"state": "mempool_only", "status": "STATE_UNCERTAIN",
                "allow_access": False}

    return {"state": "confirmed_chain", "status": "ALLOW",
            "allow_access": True}


def double_sha256(data: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(data).digest()).digest()


def verify_block_header_hash(header_hex: str, expected_blockhash_hex: str) -> bool:
    """Strictly validate an 80-byte raw header and its internal block hash."""
    try:
        if not isinstance(header_hex, str) or len(header_hex) != 160:
            return False
        header = bytes.fromhex(header_hex)
        if not isinstance(expected_blockhash_hex, str):
            return False
        expected = expected_blockhash_hex.strip().lower()
        if len(expected) != 64:
            return False
        computed = double_sha256(header)[::-1].hex()
        return hmac.compare_digest(computed, expected)
    except (ValueError, TypeError):
        return False


def _parse_hash_hex(value) -> bytes | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) % 2 != 0 or len(value) > 64:
        return None
    try:
        return bytes.fromhex(value)
    except ValueError:
        return None


def verify_merkle_branch(txid_hex: str, siblings: list, tx_index: int,
                         expected_merkle_root_hex: str) -> bool:
    """Standard Bitcoin/BSV internal little-endian Merkle-branch verifier.

    siblings entries may be hex strings (positioned via tx_index LSB shift)
    or TSC-style dicts {"hash": hex, "pos": "L"|"R"}. A "*" hash means the
    sibling is a duplicate of the current hash (Bitcoin odd-leaf duplication).
    """
    try:
        if not isinstance(tx_index, int) or isinstance(tx_index, bool) \
                or tx_index < 0:
            return False
        txid = _parse_hash_hex(txid_hex)
        expected = _parse_hash_hex(expected_merkle_root_hex)
        if txid is None or expected is None or len(txid) != 32 \
                or len(expected) != 32:
            return False
        if not isinstance(siblings, list):
            return False

        cur = txid
        idx = tx_index
        for sibling in siblings:
            if isinstance(sibling, dict):
                sib_hash = _parse_hash_hex(sibling.get("hash"))
                pos = sibling.get("pos")
                if pos == "*":
                    sib_hash = cur
                elif pos not in ("L", "R"):
                    return False
            elif isinstance(sibling, str):
                sib_hash = _parse_hash_hex(sibling)
                pos = "L" if (idx & 1) == 0 else "R"
            else:
                return False
            if sib_hash is None or len(sib_hash) != 32:
                return False
            if pos == "L":
                cur = double_sha256(sib_hash + cur)
            else:
                cur = double_sha256(cur + sib_hash)
            idx >>= 1

        return cur == expected
    except (ValueError, TypeError, AttributeError):
        return False


def observer_b_configured() -> bool:
    """True iff env BSV_OBSERVER_B_URL_TEMPLATE is a valid URL template.

    Valid means: non-empty, starts with http:// or https://, and contains
    the {txid} placeholder.
    """
    template = os.getenv("BSV_OBSERVER_B_URL_TEMPLATE", "")
    if not template:
        return False
    template = template.strip()
    if not (template.startswith("http://") or template.startswith("https://")):
        return False
    return "{txid}" in template


def _observer_b_url(txid: str) -> str:
    """Substitute {txid} into the configured URL template."""
    template = os.getenv("BSV_OBSERVER_B_URL_TEMPLATE", "").strip()
    return template.replace("{txid}", txid)


def _observer_b_error(message: str) -> dict:
    return {"root_hex": None, "blockhash": None, "confirmations": None,
            "error": message}


def _parse_woc_tx_json(body: bytes, expected_root_hex: str) -> dict:
    """Scan a WOC tx JSON for a vault output matching the expected root.

    Looks for scriptPubKey hex containing b"CC_VAULT\\x00v2\\x00" followed by
    a 32-byte root whose trailing length byte is in (0, 2).
    """
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return _observer_b_error("woc_tx_json: malformed response body")

    if not isinstance(data, dict):
        return _observer_b_error("woc_tx_json: response is not a JSON object")

    expected = expected_root_hex.strip().lower()
    if len(expected) != 64:
        return _observer_b_error("woc_tx_json: invalid expected_root_hex")
    expected_bytes = bytes.fromhex(expected)

    marker = b"CC_VAULT\x00v2\x00"
    found = False

    def _scan_script_pubkey_hex(hex_str):
        nonlocal found
        if not isinstance(hex_str, str):
            return
        try:
            raw = bytes.fromhex(hex_str)
        except ValueError:
            return
        start = 0
        while True:
            idx = raw.find(marker, start)
            if idx < 0:
                return
            after = idx + len(marker)
            if after + 32 <= len(raw):
                root = raw[after:after + 32]
                trailing = raw[after + 32:]
                if root == expected_bytes and len(trailing) in (1, 2) \
                        and trailing[-1] in (0, 2):
                    found = True
                    return
            start = idx + 1

    def _walk(node):
        if isinstance(node, dict):
            spk = node.get("scriptPubKey")
            if isinstance(spk, dict):
                _scan_script_pubkey_hex(spk.get("hex"))
            for value in node.values():
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(data)

    confirmations = data.get("confirmations")
    if not isinstance(confirmations, int) or isinstance(confirmations, bool):
        confirmations = None
    blockhash = _norm_hex(data.get("blockhash"))

    return {"root_hex": expected if found else None,
            "blockhash": blockhash,
            "confirmations": confirmations,
            "error": None if found else "woc_tx_json: vault output not found"}


def fetch_observer_b(txid: str, expected_root_hex: str, *,
                     timeout: int = HTTP_TIMEOUT_SECONDS) -> dict:
    """Fetch observer B's view of a transaction, retrying transient failures.

    Never raises: all failures are returned as {"error": ...} dicts.
    """
    if not observer_b_configured():
        return _observer_b_error("BSV_OBSERVER_B_URL_TEMPLATE not configured")

    fmt = os.getenv("BSV_OBSERVER_B_FORMAT", "observer_json").strip()
    url = _observer_b_url(txid)

    last_error = "observer B fetch failed"
    for attempt in range(RETRY_ATTEMPTS):
        try:
            request = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read()

            if fmt == "woc_tx_json":
                return _parse_woc_tx_json(body, expected_root_hex)

            try:
                data = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return _observer_b_error("observer_json: malformed response body")
            if not isinstance(data, dict):
                return _observer_b_error("observer_json: response is not a JSON object")

            root_hex = _norm_hex(data.get("root_hex"))
            blockhash = _norm_hex(data.get("blockhash"))
            confirmations = data.get("confirmations")
            if not isinstance(confirmations, int) or isinstance(confirmations, bool):
                confirmations = None
            error = data.get("error")
            if not isinstance(error, str):
                error = None
            return {"root_hex": root_hex, "blockhash": blockhash,
                    "confirmations": confirmations, "error": error}
        except urllib.error.HTTPError as exc:
            if is_transient_http_status(exc.code) and attempt < RETRY_ATTEMPTS - 1:
                time.sleep(retry_delay(attempt))
                last_error = f"HTTP {exc.code}"
                continue
            last_error = f"HTTP {exc.code}"
            break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < RETRY_ATTEMPTS - 1:
                time.sleep(retry_delay(attempt))
                last_error = str(exc) or exc.__class__.__name__
                continue
            last_error = str(exc) or exc.__class__.__name__
            break

    return _observer_b_error(last_error)


def fetch_observer_b_stub():
    """Fail-closed stub: no fabricated fallback URL."""
    if not observer_b_configured():
        return _observer_b_error("BSV_OBSERVER_B_URL_TEMPLATE not configured")
    return _observer_b_error("observer B fetch not implemented")
