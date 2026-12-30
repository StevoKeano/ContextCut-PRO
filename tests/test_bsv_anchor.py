"""Tests for bsv_anchor.py — BSV testnet OP_RETURN anchoring backend."""

import base64
import hashlib
import os
import sqlite3
from unittest.mock import MagicMock, patch

import fitz
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

import bsv_anchor
import ownership_ledger
import tile_gate

DOC_ID = "sample.pdf"
# valid compressed testnet WIF for priv=1
FAKE_WIF = "cMahea7zqjxrtgAbB7LSGbcQUr1uX1ojuat9jZodMN87JcbXMTcA"
FAKE_UTXO = {"tx_hash": "cd" * 32, "tx_pos": 1, "value": 10_000}


def _keypair():
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()
    pub_b64 = base64.b64encode(pub.public_bytes_raw()).decode()
    return priv, pub_b64


def _sign(priv, doc_id, doc_sha256, action, from_pubkey, to_pubkey,
          prev_tx_hash=""):
    payload = ownership_ledger.build_sign_payload(
        doc_id, doc_sha256, action, from_pubkey, to_pubkey, prev_tx_hash)
    sig = priv.sign(ownership_ledger.canonical_json(payload).encode())
    return base64.b64encode(sig).decode()


@pytest.fixture()
def vault(tmp_path, monkeypatch):
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    monkeypatch.setenv("CC_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("CC_AUDIT_DB", str(tmp_path / "audit.db"))
    monkeypatch.setenv("CC_LEDGER_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("CC_LEASE_SECRET", "test-secret")
    monkeypatch.delenv("CC_ANCHOR_BACKEND", raising=False)
    monkeypatch.delenv("BSV_TESTNET_WIF", raising=False)
    ownership_ledger.set_anchor_backend(None)
    tile_gate._REVOKED_SIDS.clear()

    doc = fitz.open()
    for _ in range(2):
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 100), "ContextCut bsv anchor test page", fontsize=14)
    doc.save(vault_dir / DOC_ID)
    doc.close()
    return vault_dir


@pytest.fixture()
def client(vault):
    return TestClient(tile_gate.app)


def _mint(client, priv, pub_b64, doc_sha256):
    sig = _sign(priv, DOC_ID, doc_sha256, "MINT", pub_b64, None)
    return client.post("/api/vault/ownership/mint", json={
        "doc_id": DOC_ID, "doc_sha256": doc_sha256,
        "owner_pubkey": pub_b64, "signature": sig,
    })


def _doc_sha256(vault_dir) -> str:
    return hashlib.sha256((vault_dir / DOC_ID).read_bytes()).hexdigest()


def _ledger_row(tx_hash):
    con = sqlite3.connect(os.environ["CC_LEDGER_DB"])
    try:
        cur = con.execute(
            "SELECT anchor_txid, anchor_network, anchor_status, anchor_error "
            "FROM ownership_tx WHERE tx_hash = ?", (tx_hash,))
        return cur.fetchone()
    finally:
        con.close()


def _woc_mock(json_value):
    """A requests mock: GET returns the given JSON, POST returns a txid string."""
    get_resp = MagicMock()
    get_resp.raise_for_status = MagicMock()
    get_resp.json.return_value = json_value
    post_resp = MagicMock()
    post_resp.raise_for_status = MagicMock()
    post_resp.json.return_value = "deadbeef" * 8
    return get_resp, post_resp


def test_default_noop_anchor_status_none(client, vault):
    priv, pub = _keypair()
    sha = _doc_sha256(vault)
    r = _mint(client, priv, pub, sha)
    assert r.status_code == 200
    tx_hash = r.json()["tx"]["tx_hash"]

    row = _ledger_row(tx_hash)
    assert row == (None, None, "NONE", None)

    state = client.get(f"/api/vault/ownership/{DOC_ID}").json()
    assert state["anchor_status"] == "NONE"
    assert state["anchor_txid"] is None


def test_bsv_testnet_backend_anchors(client, vault, monkeypatch):
    monkeypatch.setenv("CC_ANCHOR_BACKEND", "bsv_testnet")
    monkeypatch.setenv("BSV_TESTNET_WIF", FAKE_WIF)

    priv, pub = _keypair()
    sha = _doc_sha256(vault)

    get_resp, post_resp = _woc_mock([FAKE_UTXO])

    with patch.object(bsv_anchor.requests, "get", return_value=get_resp), \
         patch.object(bsv_anchor.requests, "post", return_value=post_resp) as post:
        r = _mint(client, priv, pub, sha)
    assert r.status_code == 200

    # broadcast endpoint hit with a txhex payload
    assert post.call_count == 1
    url = post.call_args[0][0]
    assert url.endswith("/tx/raw")
    assert "txhex" in post.call_args[1]["json"]

    # the OP_RETURN carries the salted commitment hash, not the tx_hash
    txhex = post.call_args[1]["json"]["txhex"]
    commitment = r.json()["tx"]["commitment_hash"]
    assert bytes.fromhex(commitment).hex() in txhex
    assert bytes.fromhex(r.json()["tx"]["tx_hash"]).hex() not in txhex

    tx_hash = r.json()["tx"]["tx_hash"]
    row = _ledger_row(tx_hash)
    assert row[0] == "deadbeef" * 8
    assert row[1] == "bsv_testnet"
    assert row[2] == "ANCHORED"
    assert row[3] is None

    state = client.get(f"/api/vault/ownership/{DOC_ID}").json()
    assert state["anchor_txid"] == "deadbeef" * 8
    assert state["anchor_network"] == "bsv_testnet"
    assert state["anchor_status"] == "ANCHORED"


def test_bsv_broadcast_failure_marks_failed_keeps_chain(client, vault, monkeypatch):
    monkeypatch.setenv("CC_ANCHOR_BACKEND", "bsv_testnet")
    monkeypatch.setenv("BSV_TESTNET_WIF", FAKE_WIF)

    priv, pub = _keypair()
    sha = _doc_sha256(vault)

    get_resp, _ = _woc_mock([FAKE_UTXO])
    with patch.object(bsv_anchor.requests, "get", return_value=get_resp), \
         patch.object(bsv_anchor.requests, "post",
                      side_effect=bsv_anchor.requests.ConnectionError("boom")):
        r = _mint(client, priv, pub, sha)
    assert r.status_code == 200  # local ledger row still written

    tx_hash = r.json()["tx"]["tx_hash"]
    row = _ledger_row(tx_hash)
    assert row[0] is None
    assert row[2] == "FAILED"
    assert row[3]  # anchor_error populated

    # local chain integrity unaffected
    assert ownership_ledger.verify_chain(DOC_ID) is True
    state = client.get(f"/api/vault/ownership/{DOC_ID}").json()
    assert state["anchor_status"] == "FAILED"
    assert state["chain_valid"] is True


def test_bsv_backend_requires_wif(monkeypatch):
    monkeypatch.setenv("CC_ANCHOR_BACKEND", "bsv_testnet")
    monkeypatch.delenv("BSV_TESTNET_WIF", raising=False)
    with pytest.raises(RuntimeError, match="BSV_TESTNET_WIF"):
        bsv_anchor.BsvTestnetAnchor()


def test_wif_roundtrip_and_tx_construction():
    # priv=1 compressed WIF on testnet prefix 0xEF
    wif = bsv_anchor._b58check_encode(
        b"\xef" + b"\x00" * 31 + b"\x01" + b"\x01")
    priv_int = bsv_anchor.wif_to_priv_int(wif)
    assert priv_int == 1
    addr = bsv_anchor.priv_int_to_address(priv_int)
    # testnet P2PKH addresses use version byte 0x6f -> base58 starts with 'n'/'m'
    assert addr.startswith("n") or addr.startswith("m")
    txhex = bsv_anchor.build_anchor_tx(priv_int, "ab" * 32)
    assert len(txhex) > 100
    # OP_FALSE OP_RETURN marker (00 6a) present in the serialized tx
    assert "006a" in txhex


def test_tx_serialization_order_and_utxo_vout():
    priv_int = 1
    utxo = {"tx_hash": "cd" * 32, "tx_pos": 7, "value": 10_000}
    txhex = bsv_anchor.build_anchor_tx(priv_int, "ab" * 32, utxo=utxo)
    tx = bytes.fromhex(txhex)
    # version 1 LE
    assert tx[:4] == b"\x01\x00\x00\x00"
    # input count 1
    assert tx[4] == 0x01
    # prev_txid stored little-endian (reversed from the WOC hex form)
    assert tx[5:37] == bytes.fromhex("cd" * 32)[::-1]
    # utxo_vout is the actual tx_pos, not hardcoded 0
    assert tx[37:41] == (7).to_bytes(4, "little")


def test_bip143_sighash_invariants():
    nversion = b"\x01\x00\x00\x00"
    prev_txid = bytes.fromhex("cd" * 32)[::-1]
    utxo_vout = 1
    script_code = bsv_anchor._p2pkh_script(b"\x00" * 20)
    value_sat = 10_000
    sequence = b"\x00\x00\x00\x00"
    hash_outputs = hashlib.sha256(b"outputs").digest()
    nlocktime = b"\x00\x00\x00\x00"

    sighash = bsv_anchor._bip143_sighash(
        nversion, prev_txid, utxo_vout, script_code, value_sat,
        sequence, hash_outputs, nlocktime)

    # recompute the preimage by hand per the BIP-143 spec
    hash_prevouts = hashlib.sha256(
        hashlib.sha256(prev_txid + utxo_vout.to_bytes(4, "little")).digest()
    ).digest()
    hash_sequence = hashlib.sha256(
        hashlib.sha256(sequence).digest()).digest()
    preimage = (
        nversion + hash_prevouts + hash_sequence +
        prev_txid + utxo_vout.to_bytes(4, "little") +
        bsv_anchor._varint(len(script_code)) + script_code +
        value_sat.to_bytes(8, "little") + sequence +
        hash_outputs + nlocktime +
        bsv_anchor.SIGHASH_ALL_FORKID.to_bytes(4, "little")
    )
    expected = hashlib.sha256(hashlib.sha256(preimage).digest()).digest()
    assert sighash == expected


def test_op_return_uses_op_false_prefix():
    txhex = bsv_anchor.build_anchor_tx(1, "ab" * 32)
    tx = bytes.fromhex(txhex)
    # locate the OP_RETURN output: value 0 (8 bytes) + varint(len) + 00 6a.
    # Anchor the search on the full marker (00 6a + length + CC_VAULT) so a
    # 00 6a byte pair inside the DER signature can't false-match.
    marker = b"\x00\x6a" + bsv_anchor._varint(
        len(bsv_anchor.PROTOCOL_PREFIX) + 1 + len(bsv_anchor.PROTOCOL_VERSION)
        + 1 + 32) + bsv_anchor.PROTOCOL_PREFIX
    idx = tx.find(marker)
    assert idx != -1
    # the 8 bytes before the script length varint are the zero value
    assert tx[idx - 9:idx - 1] == b"\x00" * 8
    # the CC_VAULT protocol prefix follows the length varint
    assert b"CC_VAULT" in tx[idx:]


def test_anchor_returns_none_without_utxo(client, vault, monkeypatch):
    monkeypatch.setenv("CC_ANCHOR_BACKEND", "bsv_testnet")
    monkeypatch.setenv("BSV_TESTNET_WIF", FAKE_WIF)

    priv, pub = _keypair()
    sha = _doc_sha256(vault)

    get_resp, post_resp = _woc_mock([])  # no unspent outputs
    with patch.object(bsv_anchor.requests, "get", return_value=get_resp), \
         patch.object(bsv_anchor.requests, "post", return_value=post_resp) as post:
        r = _mint(client, priv, pub, sha)
    assert r.status_code == 200
    # no broadcast attempted without a spendable UTXO
    assert post.call_count == 0
    tx_hash = r.json()["tx"]["tx_hash"]
    row = _ledger_row(tx_hash)
    assert row[2] == "FAILED"


def test_outer_exception_clears_pending_change_in_memory_and_on_disk(
        tmp_path, monkeypatch):
    pending_path = tmp_path / "bsv_pending_change.json"
    monkeypatch.setenv("BSV_PENDING_CHANGE_PATH", str(pending_path))
    backend = bsv_anchor.BsvTestnetAnchor(wif=FAKE_WIF)
    # seed both the in-memory cache and the on-disk file
    backend._set_pending_change({"txid": "cd" * 32, "vout": 1, "value": 10_000})
    assert backend._pending_change is not None
    assert pending_path.exists()

    # force an exception in the outer try (e.g. UTXO fetch failure)
    with patch.object(backend, "_fetch_funding_utxo",
                      side_effect=bsv_anchor.requests.ConnectionError("boom")):
        result = backend.anchor("ab" * 32)

    assert result is None
    assert backend._pending_change is None
    assert not pending_path.exists()


def test_transient_broadcast_failure_retries_and_succeeds(monkeypatch):
    monkeypatch.setenv("BSV_PENDING_CHANGE_PATH",
                      "/tmp/bsv_pending_change_test_missing.json")
    backend = bsv_anchor.BsvTestnetAnchor(wif=FAKE_WIF)

    get_resp, post_resp = _woc_mock([FAKE_UTXO])
    calls = []

    def flaky_post(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise bsv_anchor.requests.ConnectionError("transient")
        return post_resp

    with patch.object(bsv_anchor.requests, "get", return_value=get_resp), \
         patch.object(bsv_anchor.requests, "post", side_effect=flaky_post), \
         patch.object(bsv_anchor.time, "sleep") as sleep_mock:
        txid = backend.anchor("ab" * 32)

    assert txid == "deadbeef" * 8
    assert len(calls) == 2  # one transient failure, one bounded retry
    sleep_mock.assert_called_once()  # jittered backoff between attempts


def test_verify_anchor_checks_op_return():
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {
        "scriptPubKeys": [
            {"scriptHex": "006a19" + bsv_anchor.PROTOCOL_PREFIX.hex() + "00" +
             bsv_anchor.PROTOCOL_VERSION.hex() + "00" + "cd" * 32},
        ]
    }
    backend = bsv_anchor.BsvTestnetAnchor(wif=FAKE_WIF)
    with patch.object(bsv_anchor.requests, "get", return_value=fake_resp):
        assert backend.verify_anchor("deadbeef") is True