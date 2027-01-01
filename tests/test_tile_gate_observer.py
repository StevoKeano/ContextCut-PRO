"""Tests for tile_gate._ledger_anchor_for_doc observer gating.

Runs entirely against a tmp_path SQLite ledger DB (CC_LEDGER_DB) with
monkeypatched bsv_anchor / chain_observer modules. Never touches
/var/lib/contextcut/ or external URLs.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import tile_gate  # noqa: E402

DOC_ID = "observer-test.pdf"
TXID = "ab" * 32
ROOT = "cd" * 32
BLOCKHASH = "ef" * 32


@pytest.fixture()
def ledger_db(tmp_path, monkeypatch):
    db_path = tmp_path / "ownership_ledger.db"
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE anchor_batch ("
        "batch_id INTEGER PRIMARY KEY, "
        "merkle_root TEXT, "
        "anchor_txid TEXT, "
        "anchored_at_utc TEXT, "
        "anchor_network TEXT)"
    )
    con.execute(
        "CREATE TABLE ownership_tx ("
        "doc_id TEXT, batch_id INTEGER, anchor_network TEXT)"
    )
    con.commit()
    con.close()
    monkeypatch.setenv("CC_LEDGER_DB", str(db_path))
    monkeypatch.setenv("CC_ANCHOR_MIN_CONFIRMATIONS", "0")
    return db_path


def _insert_anchor(db_path: Path, anchor_txid: str | None) -> None:
    con = sqlite3.connect(db_path)
    con.execute(
        "INSERT INTO anchor_batch "
        "(batch_id, merkle_root, anchor_txid, anchored_at_utc, anchor_network) "
        "VALUES (1, ?, ?, '2026-01-01T00:00:00Z', 'testnet')",
        (ROOT, anchor_txid),
    )
    con.execute(
        "INSERT INTO ownership_tx (doc_id, batch_id, anchor_network) "
        "VALUES (?, 1, 'testnet')",
        (DOC_ID,),
    )
    con.commit()
    con.close()


def _obs_a(**overrides):
    base = {
        "error": None,
        "op_return_contains_root": True,
        "confirmations": 3,
        "root_hex": ROOT,
        "blockhash": BLOCKHASH,
    }
    base.update(overrides)
    return base


def _obs_b(**overrides):
    base = {
        "error": None,
        "root_hex": ROOT,
        "blockhash": BLOCKHASH,
        "confirmations": 3,
    }
    base.update(overrides)
    return base


def _install_observer_mocks(monkeypatch, obs_a_result=None, obs_b_result=None,
                            b_configured=False, raise_exc=None):
    import types

    bsv_anchor = types.ModuleType("bsv_anchor")

    class BsvTestnetAnchor:
        def observe_anchor_v2(self, txid, root_hex, min_confirmations=0):
            if raise_exc is not None:
                raise raise_exc
            return obs_a_result

    bsv_anchor.BsvTestnetAnchor = BsvTestnetAnchor
    monkeypatch.setitem(sys.modules, "bsv_anchor", bsv_anchor)

    chain_observer = types.ModuleType("chain_observer")
    chain_observer.fetch_observer_b = lambda txid, root: obs_b_result
    chain_observer.observer_b_configured = lambda: b_configured
    chain_observer.evaluate_observers = tile_gate.__dict__.get(
        "evaluate_observers") or _real_evaluate_observers()
    monkeypatch.setitem(sys.modules, "chain_observer", chain_observer)


def _real_evaluate_observers():
    import chain_observer
    return chain_observer.evaluate_observers


def test_anchor_txid_absent_is_uncertain(ledger_db, monkeypatch):
    _insert_anchor(ledger_db, None)
    _install_observer_mocks(monkeypatch)
    result = tile_gate._ledger_anchor_for_doc(DOC_ID)
    assert result is not None
    assert result["verified"] is False
    assert result["observer_status"] == "STATE_UNCERTAIN"
    assert result["observer_state"] == "observer_unavailable"
    assert result["observer_allow_access"] is False


def test_single_observer_confirmed_but_b_unconfigured(ledger_db, monkeypatch):
    _insert_anchor(ledger_db, TXID)
    _install_observer_mocks(
        monkeypatch,
        obs_a_result=_obs_a(),
        obs_b_result=None,
        b_configured=False,
    )
    result = tile_gate._ledger_anchor_for_doc(DOC_ID)
    assert result["verified"] is True
    assert result["observer_b_configured"] is False
    assert result["observer_status"] == "STATE_UNCERTAIN"
    assert result["observer_allow_access"] is False


def test_observers_agree_confirmed_chain(ledger_db, monkeypatch):
    _insert_anchor(ledger_db, TXID)
    _install_observer_mocks(
        monkeypatch,
        obs_a_result=_obs_a(),
        obs_b_result=_obs_b(),
        b_configured=True,
    )
    result = tile_gate._ledger_anchor_for_doc(DOC_ID)
    assert result["verified"] is True
    assert result["observer_status"] == "ALLOW"
    assert result["observer_state"] == "confirmed_chain"
    assert result["observer_allow_access"] is True


def test_observers_disagree_on_blockhash(ledger_db, monkeypatch):
    _insert_anchor(ledger_db, TXID)
    _install_observer_mocks(
        monkeypatch,
        obs_a_result=_obs_a(),
        obs_b_result=_obs_b(blockhash="01" * 32),
        b_configured=True,
    )
    result = tile_gate._ledger_anchor_for_doc(DOC_ID)
    assert result["observer_status"] == "STATE_UNCERTAIN"
    assert result["observer_state"] == "disagreement"
    assert result["observer_allow_access"] is False


def test_observe_anchor_v2_raises_fails_closed(ledger_db, monkeypatch):
    _insert_anchor(ledger_db, TXID)
    _install_observer_mocks(
        monkeypatch,
        raise_exc=RuntimeError("observer offline"),
    )
    result = tile_gate._ledger_anchor_for_doc(DOC_ID)
    assert result["verified"] is False
    assert result["observer_status"] == "STATE_UNCERTAIN"
    assert result["observer_state"] == "observer_unavailable"
    assert result["observer_allow_access"] is False


def test_missing_anchor_reports_observer_b_configured_true(ledger_db, monkeypatch):
    _insert_anchor(ledger_db, None)
    _install_observer_mocks(monkeypatch)
    import chain_observer
    monkeypatch.setattr(chain_observer, "observer_b_configured",
                        lambda: True)
    monkeypatch.setenv("BSV_OBSERVER_B_URL_TEMPLATE",
                       "http://127.0.0.1:9/tx/{txid}")
    result = tile_gate._ledger_anchor_for_doc(DOC_ID)
    assert result is not None
    assert result["verified"] is False
    assert result["observer_status"] == "STATE_UNCERTAIN"
    assert result["observer_b_configured"] is True


def _spv_fixtures():
    import hashlib

    def dsha(b: bytes) -> bytes:
        return hashlib.sha256(hashlib.sha256(b).digest()).digest()

    txid_a = bytes.fromhex("11" * 32)
    txid_b = bytes.fromhex("22" * 32)
    merkle_root = hashlib.sha256(
        hashlib.sha256(txid_a[::-1] + txid_b[::-1]).digest()).digest()
    header = (
        (1).to_bytes(4, "little")
        + b"\x00" * 32
        + merkle_root
        + (1700000000).to_bytes(4, "little")
        + (0x2000FFFF).to_bytes(4, "little")
        + (12345).to_bytes(4, "little")
    )
    assert len(header) == 80
    expected_blockhash = dsha(header)[::-1].hex()
    return txid_a[::-1].hex(), expected_blockhash, header.hex()


def _serve_spv(header_hex: str, proof: dict):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    header_body = header_hex.encode("ascii")
    proof_body = json.dumps(proof).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if "{blockhash}" in self.path or "header" in self.path:
                body = header_body
            else:
                body = proof_body
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_spv_templates_valid_loopback(monkeypatch):
    import chain_observer

    txid_a, expected_blockhash, header_hex = _spv_fixtures()
    proof = {"index": 0, "siblings": [{"hash": "22" * 32, "pos": "R"}],
             "merkle_root": None, "blockhash": expected_blockhash}
    server, thread = _serve_spv(header_hex, proof)
    try:
        port = server.server_address[1]
        monkeypatch.setenv("BSV_HEADER_URL_TEMPLATE",
                           f"http://127.0.0.1:{port}/header/{{blockhash}}")
        monkeypatch.setenv("BSV_MERKLE_PROOF_URL_TEMPLATE",
                           f"http://127.0.0.1:{port}/proof/{{txid}}")
        result = chain_observer.verify_tx_spv_via_templates(
            txid_a, expected_blockhash, timeout=5)
        assert result["spv_verified"] is True
        assert result["header_ok"] is True
        assert result["merkle_ok"] is True
        assert result["error"] is None
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_spv_templates_blockhash_mismatch_fails_closed(monkeypatch):
    import chain_observer

    txid_a, expected_blockhash, header_hex = _spv_fixtures()
    wrong_blockhash = "ef" * 32
    proof = {"index": 0, "siblings": [{"hash": "22" * 32, "pos": "R"}],
             "merkle_root": None, "blockhash": wrong_blockhash}
    server, thread = _serve_spv(header_hex, proof)
    try:
        port = server.server_address[1]
        monkeypatch.setenv("BSV_HEADER_URL_TEMPLATE",
                           f"http://127.0.0.1:{port}/header/{{blockhash}}")
        monkeypatch.setenv("BSV_MERKLE_PROOF_URL_TEMPLATE",
                           f"http://127.0.0.1:{port}/proof/{{txid}}")
        result = chain_observer.verify_tx_spv_via_templates(
            txid_a, expected_blockhash, timeout=5)
        assert result["header_ok"] is True
        assert result["merkle_ok"] is False
        assert result["spv_verified"] is False
        assert isinstance(result["error"], str)
        assert "blockhash mismatch" in result["error"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_spv_templates_tampered_merkle_fails_closed(monkeypatch):
    import chain_observer

    txid_a, expected_blockhash, header_hex = _spv_fixtures()
    tampered_sibling = "23" + "22" * 31
    proof = {"index": 0, "siblings": [{"hash": tampered_sibling, "pos": "R"}],
             "merkle_root": None, "blockhash": expected_blockhash}
    server, thread = _serve_spv(header_hex, proof)
    try:
        port = server.server_address[1]
        monkeypatch.setenv("BSV_HEADER_URL_TEMPLATE",
                           f"http://127.0.0.1:{port}/header/{{blockhash}}")
        monkeypatch.setenv("BSV_MERKLE_PROOF_URL_TEMPLATE",
                           f"http://127.0.0.1:{port}/proof/{{txid}}")
        result = chain_observer.verify_tx_spv_via_templates(
            txid_a, expected_blockhash, timeout=5)
        assert result["header_ok"] is True
        assert result["merkle_ok"] is False
        assert result["spv_verified"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_spv_templates_unconfigured_fails_closed(monkeypatch):
    import chain_observer

    monkeypatch.delenv("BSV_HEADER_URL_TEMPLATE", raising=False)
    monkeypatch.delenv("BSV_MERKLE_PROOF_URL_TEMPLATE", raising=False)
    result = chain_observer.verify_tx_spv_via_templates(
        "11" * 32, "ef" * 32, timeout=5)
    assert result["spv_verified"] is False
    assert result["header_ok"] is False
    assert result["merkle_ok"] is False
    assert isinstance(result["error"], str) and result["error"]