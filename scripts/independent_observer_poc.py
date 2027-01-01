#!/usr/bin/env python3
"""independent_observer_poc.py — standalone dual-observer consensus POC.

Stdlib only. No HTTP servers, no sockets, no writes outside the repo.

Imports the pure evaluate_observers() and SPV helpers from chain_observer
and runs an in-process self-test, printing a compact single-line JSON result.
Exit 0 only if all cases pass.
"""

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from chain_observer import (  # noqa: E402
    RETRY_ATTEMPTS,
    evaluate_observers,
    fetch_observer_b,
    fetch_observer_b_stub,
    verify_block_header_hash,
    verify_merkle_branch,
)


def _observer(root_hex="ab" * 32, blockhash="cd" * 32, confirmations=3):
    return {"root_hex": root_hex, "blockhash": blockhash,
            "confirmations": confirmations, "error": None}


def _serve_loopback(handler_cls):
    """Start a loopback ThreadingHTTPServer on an ephemeral port.

    Returns (server, base_url) where base_url includes the {txid} template
    placeholder form for BSV_OBSERVER_B_URL_TEMPLATE.
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    return server, f"http://127.0.0.1:{port}/tx/{{txid}}"


def _run_http_cases():
    cases = []
    root_hex = "ab" * 32
    blockhash = "cd" * 32

    # Case 13: observer B HTTP agreement -> ALLOW
    class AgreeHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"root_hex": root_hex, "blockhash": blockhash,
                               "confirmations": 3, "error": None}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = None
    saved = {k: os.environ.get(k) for k in
               ("BSV_OBSERVER_B_URL_TEMPLATE", "BSV_OBSERVER_B_FORMAT")}
    try:
        server, template = _serve_loopback(AgreeHandler)
        os.environ["BSV_OBSERVER_B_URL_TEMPLATE"] = template
        os.environ.pop("BSV_OBSERVER_B_FORMAT", None)
        obs_b = fetch_observer_b("beef" * 8, root_hex)
        r = evaluate_observers(_observer(), obs_b, min_confirmations=1)
        cases.append({"case": "http_observer_b_agree", "expected": "ALLOW",
                      "got": r["status"], "passed": r["status"] == "ALLOW"
                      and r["state"] == "confirmed_chain"
                      and r["allow_access"] is True})
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # Case 14: observer B HTTP disagreement -> STATE_UNCERTAIN
    class DisagreeHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"root_hex": "ef" * 32, "blockhash": blockhash,
                               "confirmations": 3, "error": None}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = None
    try:
        server, template = _serve_loopback(DisagreeHandler)
        os.environ["BSV_OBSERVER_B_URL_TEMPLATE"] = template
        os.environ.pop("BSV_OBSERVER_B_FORMAT", None)
        obs_b = fetch_observer_b("beef" * 8, root_hex)
        r = evaluate_observers(_observer(), obs_b, min_confirmations=1)
        cases.append({"case": "http_observer_b_disagree",
                      "expected": "STATE_UNCERTAIN",
                      "got": r["status"], "passed": r["status"] == "STATE_UNCERTAIN"
                      and r["state"] == "disagreement"
                      and r["allow_access"] is False})
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # Case 15: observer B HTTP 500 -> retries exhausted, fail closed
    class Fail500Handler(BaseHTTPRequestHandler):
        requests_seen = 0

        def do_GET(self):
            Fail500Handler.requests_seen += 1
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    Fail500Handler.requests_seen = 0
    server = None
    try:
        server, template = _serve_loopback(Fail500Handler)
        os.environ["BSV_OBSERVER_B_URL_TEMPLATE"] = template
        os.environ.pop("BSV_OBSERVER_B_FORMAT", None)
        obs_b = fetch_observer_b("beef" * 8, root_hex)
        r = evaluate_observers(_observer(), obs_b, min_confirmations=1)
        cases.append({"case": "http_observer_b_500_retry_fail_closed",
                      "expected": "STATE_UNCERTAIN",
                      "got": r["status"], "passed": r["status"] == "STATE_UNCERTAIN"
                      and r["state"] == "observer_unavailable"
                      and r["allow_access"] is False
                      and Fail500Handler.requests_seen == RETRY_ATTEMPTS
                      and obs_b["error"] is not None})
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # Case 16: woc_tx_json format agreement -> ALLOW
    class WocHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            needle = "CC_VAULT\x00v2\x00".encode().hex()
            script_hex = f"6a{needle}{root_hex}00"
            body = json.dumps({
                "confirmations": 3,
                "blockhash": blockhash,
                "vout": [{"scriptPubKey": {"hex": script_hex}}],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = None
    try:
        server, template = _serve_loopback(WocHandler)
        os.environ["BSV_OBSERVER_B_URL_TEMPLATE"] = template
        os.environ["BSV_OBSERVER_B_FORMAT"] = "woc_tx_json"
        obs_b = fetch_observer_b("beef" * 8, root_hex)
        r = evaluate_observers(_observer(), obs_b, min_confirmations=1)
        cases.append({"case": "http_observer_b_woc_format_agree",
                      "expected": "ALLOW",
                      "got": r["status"], "passed": r["status"] == "ALLOW"
                      and r["state"] == "confirmed_chain"
                      and r["allow_access"] is True
                      and obs_b["root_hex"] == root_hex})
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    return cases


def _run_self_test():
    cases = []

    # Case 1: agreement -> ALLOW
    r = evaluate_observers(_observer(), _observer(), min_confirmations=1)
    cases.append({"case": "agreement", "expected": "ALLOW",
                  "got": r["status"], "passed": r["status"] == "ALLOW"
                  and r["state"] == "confirmed_chain"
                  and r["allow_access"] is True})

    # Case 2: disagreement -> STATE_UNCERTAIN
    r = evaluate_observers(_observer(), _observer(root_hex="ef" * 32),
                           min_confirmations=1)
    cases.append({"case": "disagreement", "expected": "STATE_UNCERTAIN",
                  "got": r["status"], "passed": r["status"] == "STATE_UNCERTAIN"
                  and r["state"] == "disagreement"
                  and r["allow_access"] is False})

    # Case 3: mempool_only -> STATE_UNCERTAIN
    r = evaluate_observers(_observer(confirmations=0), _observer(),
                           min_confirmations=1)
    cases.append({"case": "mempool_only", "expected": "STATE_UNCERTAIN",
                  "got": r["status"], "passed": r["status"] == "STATE_UNCERTAIN"
                  and r["state"] == "mempool_only"
                  and r["allow_access"] is False})

    # Case 4: observer_unavailable -> STATE_UNCERTAIN
    r = evaluate_observers(None, _observer(), min_confirmations=1)
    cases.append({"case": "observer_unavailable", "expected": "STATE_UNCERTAIN",
                  "got": r["status"], "passed": r["status"] == "STATE_UNCERTAIN"
                  and r["state"] == "observer_unavailable"
                  and r["allow_access"] is False})

    # Case 5: bool confirmations rejected -> STATE_UNCERTAIN
    r = evaluate_observers(_observer(confirmations=True), _observer(),
                           min_confirmations=1)
    cases.append({"case": "bool_confirmations_rejected",
                  "expected": "STATE_UNCERTAIN",
                  "got": r["status"], "passed": r["status"] == "STATE_UNCERTAIN"
                  and r["state"] == "mempool_only"
                  and r["allow_access"] is False})

    # Case 6: empty fields -> observer_unavailable
    r = evaluate_observers(
        {"root_hex": None, "blockhash": "", "confirmations": 3, "error": None},
        _observer(), min_confirmations=1)
    cases.append({"case": "empty_fields_unavailable",
                  "expected": "STATE_UNCERTAIN",
                  "got": r["status"], "passed": r["status"] == "STATE_UNCERTAIN"
                  and r["state"] == "observer_unavailable"
                  and r["allow_access"] is False})

    # Case 7/8: SPV block header hash (synthetic 80-byte header)
    import hashlib
    header = bytes(range(80))
    header_hex = header.hex()
    blockhash_hex = hashlib.sha256(hashlib.sha256(header).digest()).digest()[::-1].hex()
    r = verify_block_header_hash(header_hex, blockhash_hex)
    cases.append({"case": "spv_header_valid", "expected": True, "got": r,
                  "passed": r is True})
    tampered = bytearray(header)
    tampered[0] ^= 0x01
    r = verify_block_header_hash(bytes(tampered).hex(), blockhash_hex)
    cases.append({"case": "spv_header_tampered", "expected": False, "got": r,
                  "passed": r is False})

    # Case 9/10: SPV Merkle branch (2-leaf and 3-leaf odd-duplication).
    # Vectors are true Bitcoin/BSV display big-endian hex: raw internal LE
    # hashes are combined via double_sha256(left_le + right_le), then passed
    # as raw[::-1].hex().
    def _dsha(left: bytes, right: bytes) -> bytes:
        return hashlib.sha256(hashlib.sha256(left + right).digest()).digest()

    def _be(raw: bytes) -> str:
        return raw[::-1].hex()

    leaf0 = bytes([0x11] * 32)
    leaf1 = bytes([0x22] * 32)
    root2 = _dsha(leaf0, leaf1)
    r = verify_merkle_branch(_be(leaf0), [_be(leaf1)], 0, _be(root2))
    cases.append({"case": "spv_merkle_valid", "expected": True, "got": r,
                  "passed": r is True})
    r = verify_merkle_branch(_be(leaf0), [_be(leaf1)], 0,
                              _be(bytes([0x33] * 32)))
    cases.append({"case": "spv_merkle_tampered", "expected": False, "got": r,
                  "passed": r is False})

    # Case 11: 3-leaf odd-duplication tree via TSC-style dicts
    # Tree: node01 = H(leaf0||leaf1), node22 = H(leaf2||leaf2),
    # root = H(node01||node22). For tx_index=2 the level-1 sibling is a
    # duplicate of the leaf itself ("*"), level-2 sibling is node01 (L).
    leaf2 = bytes([0x44] * 32)
    node01 = _dsha(leaf0, leaf1)
    node22 = _dsha(leaf2, leaf2)
    root3 = _dsha(node01, node22)
    r = verify_merkle_branch(
        _be(leaf2),
        [{"hash": "*", "pos": "*"},
         {"hash": _be(node01), "pos": "L"}],
        2, _be(root3))
    cases.append({"case": "spv_merkle_odd_duplication", "expected": True,
                  "got": r, "passed": r is True})

    # Case 11b: string "*" sibling on leaf index 2 of a 3-leaf tree
    r = verify_merkle_branch(
        _be(leaf2), ["*", _be(node01)], 2, _be(root3))
    cases.append({"case": "spv_merkle_string_star_odd", "expected": True,
                  "got": r, "passed": r is True})

    # Case 11c: string sibling list on leaf index 0 and index 1 of a
    # 2-leaf tree; swapped tx_index must fail closed.
    r = verify_merkle_branch(_be(leaf0), [_be(leaf1)], 0, _be(root2))
    r_swapped = verify_merkle_branch(_be(leaf0), [_be(leaf1)], 1, _be(root2))
    cases.append({"case": "spv_merkle_string_index_order", "expected": True,
                  "got": r, "passed": r is True and r_swapped is False})

    # Case 11d: out-of-range tx_index on a 2-leaf tree is rejected
    r = verify_merkle_branch(_be(leaf0), [_be(leaf1)], 2, _be(root2))
    cases.append({"case": "spv_merkle_oob_index_rejected", "expected": False,
                  "got": r, "passed": r is False})

    # Case 12: unconfigured observer B fails closed
    os.environ.pop("BSV_OBSERVER_B_URL_TEMPLATE", None)
    stub = fetch_observer_b_stub()
    r = evaluate_observers(_observer(), stub, min_confirmations=1)
    cases.append({"case": "unconfigured_observer_b_fail_closed",
                  "expected": "STATE_UNCERTAIN",
                  "got": r["status"], "passed": r["status"] == "STATE_UNCERTAIN"
                  and r["state"] == "observer_unavailable"
                  and r["allow_access"] is False
                  and stub["error"] == "BSV_OBSERVER_B_URL_TEMPLATE not configured"})

    cases.extend(_run_http_cases())

    all_passed = all(c["passed"] for c in cases)
    print(json.dumps({"cases": cases, "all_passed": all_passed},
                     separators=(",", ":")))
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(_run_self_test())
