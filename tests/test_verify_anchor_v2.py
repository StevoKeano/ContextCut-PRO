from types import SimpleNamespace
from unittest.mock import patch

import pytest

import bsv_anchor


ROOT_HEX = "e1c56320f0cc487e882169a46c2147aa7d9abaa384557b74c110976ab3348270"
OTHER_ROOT_HEX = "00" * 32


def _v2_script_hex(root_hex: str = ROOT_HEX, with_trailing_op: bool = False) -> str:
    prefix_hex = (
        bsv_anchor.PROTOCOL_PREFIX
        + b"\x00"
        + bsv_anchor.PROTOCOL_VERSION_V2
        + b"\x00"
    ).hex()
    tail = "6a" if with_trailing_op else ""
    return f"006a2c{prefix_hex}{root_hex.lower()}{tail}"


def _mock_response(payload: dict, status_code: int = 200):
    def _raise():
        if status_code >= 400:
            raise RuntimeError(f"HTTP {status_code}")

    return SimpleNamespace(
        status_code=status_code,
        raise_for_status=_raise,
        json=lambda: payload,
    )


@pytest.fixture
def anchor(monkeypatch: pytest.MonkeyPatch) -> bsv_anchor.BsvTestnetAnchor:
    monkeypatch.setattr(bsv_anchor.BsvTestnetAnchor, "__init__", lambda self: None)
    inst = bsv_anchor.BsvTestnetAnchor()
    inst._base_url = "https://api.whatsonchain.com/v1/bsv/test"
    return inst

def test_verify_anchor_v2_script_pub_keys_match_and_mismatch(anchor: bsv_anchor.BsvTestnetAnchor):
    payload = {
        "txid": "f6a534ae9e2959cb0f511726305722cf8cb2303bcb917677555b10923a479aef",
        "scriptPubKeys": [
            {"scriptHex": _v2_script_hex(ROOT_HEX).upper()},
            {"scriptHex": "76a91435f94b3bf42d1b5169ae389283d87ed4b6c474fb88ac"},
        ],
    }

    with patch("bsv_anchor.requests.get", return_value=_mock_response(payload)):
        assert anchor.verify_anchor_v2(payload["txid"]) is True
        assert anchor.verify_anchor_v2(payload["txid"], ROOT_HEX.upper()) is True
        assert anchor.verify_anchor_v2(payload["txid"], OTHER_ROOT_HEX) is False


def test_verify_anchor_v2_vout_hex_match_and_mismatch(anchor: bsv_anchor.BsvTestnetAnchor):
    payload = {
        "txid": "f6a534ae9e2959cb0f511726305722cf8cb2303bcb917677555b10923a479aef",
        "vout": [
            {"scriptPubKey": {"hex": _v2_script_hex(ROOT_HEX, with_trailing_op=True)}},
            {"scriptPubKey": {"hex": "76a91435f94b3bf42d1b5169ae389283d87ed4b6c474fb88ac"}},
        ],
    }

    with patch("bsv_anchor.requests.get", return_value=_mock_response(payload)):
        assert anchor.verify_anchor_v2(payload["txid"]) is True
        assert anchor.verify_anchor_v2(payload["txid"], f"  {ROOT_HEX}  ") is True
        assert anchor.verify_anchor_v2(payload["txid"], OTHER_ROOT_HEX) is False


def test_verify_anchor_v2_rejects_missing_prefix_or_http_error(anchor: bsv_anchor.BsvTestnetAnchor):
    non_v2_payload = {
        "vout": [{"scriptPubKey": {"hex": f"006a20{ROOT_HEX}"}}],
    }

    with patch("bsv_anchor.requests.get", return_value=_mock_response(non_v2_payload)):
        assert anchor.verify_anchor_v2("deadbeef") is False
        assert anchor.verify_anchor_v2("deadbeef", ROOT_HEX) is False

    with patch("bsv_anchor.requests.get", return_value=_mock_response({}, status_code=404)):
        assert anchor.verify_anchor_v2("deadbeef", ROOT_HEX) is False
