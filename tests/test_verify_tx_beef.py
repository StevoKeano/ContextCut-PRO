"""Tests for minimal stdlib verify_tx_beef contract."""

from __future__ import annotations

import hashlib

import pytest

from gate_errors import GateError
from verify_tx_beef import BeefTxEntry, encode_beef_bundle, verify_tx_beef


def _h(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def test_valid_beef_ancestry_and_merkle_path():
    parent_id = _h("parent-tx")
    leaf_id = _h("leaf-tx")
    sibling = _h("sibling-tx")
    root = hashlib.sha256((leaf_id + sibling).encode("ascii")).hexdigest()

    raw = encode_beef_bundle(
        leaf_id,
        [
            BeefTxEntry(txid=parent_id),
            BeefTxEntry(
                txid=leaf_id,
                inputs=(parent_id,),
                merkle_root=root,
                merkle_path=((sibling, "R"),),
            ),
        ],
    )
    res = verify_tx_beef(raw, expected_txid=leaf_id, expected_merkle_root=root)
    assert res.ok is True
    assert res.ancestry_count == 2
    assert res.merkle_verified is True


def test_rejects_truncated_and_bad_magic():
    with pytest.raises(GateError) as exc_short:
        verify_tx_beef(b"BEE1")
    assert exc_short.value.code == "E08"

    bad_magic = b"NOPE" + (2).to_bytes(4, "big") + b"{}"
    with pytest.raises(GateError) as exc_magic:
        verify_tx_beef(bad_magic)
    assert exc_magic.value.code == "E08"


def test_rejects_missing_parent_and_cycles():
    a = _h("tx-a")
    b = _h("tx-b")
    missing_parent = encode_beef_bundle(a, [BeefTxEntry(txid=a, inputs=(b,))])
    with pytest.raises(GateError) as exc_missing:
        verify_tx_beef(missing_parent)
    assert exc_missing.value.code == "E08"

    cycle = encode_beef_bundle(
        a,
        [
            BeefTxEntry(txid=a, inputs=(b,)),
            BeefTxEntry(txid=b, inputs=(a,)),
        ],
    )
    with pytest.raises(GateError) as exc_cycle:
        verify_tx_beef(cycle)
    assert exc_cycle.value.code == "E08"


def test_rejects_tampered_merkle_sibling_and_expected_txid_mismatch():
    leaf_id = _h("leaf-ok")
    sibling = _h("sib-ok")
    tampered_sibling = _h("sib-bad")
    root = hashlib.sha256((leaf_id + sibling).encode("ascii")).hexdigest()

    raw = encode_beef_bundle(
        leaf_id,
        [BeefTxEntry(txid=leaf_id, merkle_root=root, merkle_path=((tampered_sibling, "R"),))],
    )
    with pytest.raises(GateError) as exc_merkle:
        verify_tx_beef(raw, expected_merkle_root=root)
    assert exc_merkle.value.code == "E08"

    raw_ok = encode_beef_bundle(leaf_id, [BeefTxEntry(txid=leaf_id)])
    with pytest.raises(GateError) as exc_id:
        verify_tx_beef(raw_ok, expected_txid=_h("other-tx"))
    assert exc_id.value.code == "E08"
