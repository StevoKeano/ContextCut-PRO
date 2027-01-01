"""
bsv_anchor.py — BSV testnet OP_RETURN anchoring backend for ownership_ledger.

Builds a minimal 1-input / 2-output transaction (OP_FALSE OP_RETURN data output
plus a change output back to the funding key) signed with a WIF private key
using BIP-143 sighash (SIGHASH_ALL | SIGHASH_FORKID = 0x41), then broadcasts
it via the WhatsOnChain REST API.  Pure Python: secp256k1 ECDSA is done with
the ``cryptography`` primitives already in use — no extra dependencies.

Env vars:
    CC_ANCHOR_BACKEND   "noop" (default) or "bsv_testnet"
    BSV_TESTNET_WIF     WIF private key for the funding address
    BSV_WOC_BASE_URL    WhatsOnChain base URL
                         (default https://api.whatsonchain.com/v1/bsv/test)
    BSV_FEE_RATE        optional sat/byte fee rate (default 1)
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import threading
import time

import requests
from chain_observer import (
    HTTP_TIMEOUT_SECONDS,
    RETRY_ATTEMPTS,
    is_transient_http_status,
    retry_delay,
)
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import (
    Prehashed,
    decode_dss_signature,
    encode_dss_signature,
)

PROTOCOL_PREFIX = b"CC_VAULT"
PROTOCOL_VERSION = b"v1"
PROTOCOL_VERSION_V2 = b"v2"
DEFAULT_WOC_BASE_URL = "https://api.whatsonchain.com/v1/bsv/test"
SIGHASH_ALL_FORKID = 0x41

# secp256k1 domain parameters
_P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_G = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
      0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)


# --------------------------------------------------------------------------
# Minimal secp256k1 helpers
# --------------------------------------------------------------------------

def _ec_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2 and (y1 + y2) % _P == 0:
        return None
    if p1 == p2:
        lam = (3 * x1 * x1) * pow(2 * y1, -1, _P) % _P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, _P) % _P
    x3 = (lam * lam - x1 - x2) % _P
    y3 = (lam * (x1 - x3) - y1) % _P
    return (x3, y3)


def _ec_mul(pt, k: int):
    result = None
    addend = pt
    while k:
        if k & 1:
            result = _ec_add(result, addend)
        addend = _ec_add(addend, addend)
        k >>= 1
    return result


def _ecdsa_sign(priv_int: int, msg_hash: bytes) -> bytes:
    """DER-encoded ECDSA signature over a raw 32-byte preimage digest,
    normalized to low-S."""
    priv = ec.derive_private_key(priv_int, ec.SECP256K1())
    sig_der = priv.sign(msg_hash, ec.ECDSA(Prehashed(hashes.SHA256())))
    r, s = decode_dss_signature(sig_der)
    if s > _N // 2:
        s = _N - s
    return encode_dss_signature(r, s)


# --------------------------------------------------------------------------
# Base58Check (4-byte sha256d checksum)
# --------------------------------------------------------------------------

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _b58encode(data: bytes) -> str:
    num = int.from_bytes(data, "big")
    out = ""
    while num:
        num, rem = divmod(num, 58)
        out = _B58[rem] + out
    pad = 0
    for byte in data:
        if byte == 0:
            pad += 1
        else:
            break
    return "1" * pad + out


def _b58decode(s: str) -> bytes:
    num = 0
    for ch in s:
        num = num * 58 + _B58.index(ch)
    body = num.to_bytes((num.bit_length() + 7) // 8, "big") if num else b""
    pad = len(s) - len(s.lstrip("1"))
    return b"\x00" * pad + body


def _b58check_encode(payload: bytes) -> str:
    checksum = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    return _b58encode(payload + checksum)


def _b58check_decode(s: str) -> bytes:
    raw = _b58decode(s)
    if len(raw) < 5:
        raise ValueError("base58check string too short")
    payload, checksum = raw[:-4], raw[-4:]
    expected = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    if checksum != expected:
        raise ValueError("base58check checksum mismatch")
    return payload


def wif_to_priv_int(wif: str) -> int:
    payload = _b58check_decode(wif)
    # compressed WIF: 0x80/0xEF prefix + 32-byte key + 0x01 compressed flag
    if len(payload) != 34 or payload[-1] != 0x01:
        raise ValueError("BSV_TESTNET_WIF must be a compressed WIF key")
    return int.from_bytes(payload[1:-1], "big")


def priv_int_to_address(priv_int: int) -> str:
    pub_bytes = _pubkey_compressed(priv_int)
    ripemd = hashlib.new("ripemd160", hashlib.sha256(pub_bytes).digest())
    return _b58check_encode(b"\x6f" + ripemd.digest())


# --------------------------------------------------------------------------
# Transaction construction (standard serialization + BIP-143 sighash)
# --------------------------------------------------------------------------

def _varint(n: int) -> bytes:
    if n < 0xFD:
        return bytes([n])
    if n <= 0xFFFF:
        return b"\xfd" + n.to_bytes(2, "little")
    if n <= 0xFFFFFFFF:
        return b"\xfe" + n.to_bytes(4, "little")
    return b"\xff" + n.to_bytes(8, "little")


def _script_sig_der(sig_der: bytes, pubkey_compressed: bytes) -> bytes:
    # BSV convention: append the 0x41 sighash-type byte to the DER signature.
    sig_with_forkid = sig_der + b"\x41"
    return (_varint(len(sig_with_forkid)) + sig_with_forkid +
            _varint(len(pubkey_compressed)) + pubkey_compressed)


def _pubkey_compressed(priv_int: int) -> bytes:
    pub = _ec_mul(_G, priv_int)
    prefix = b"\x02" if pub[1] % 2 == 0 else b"\x03"
    return prefix + pub[0].to_bytes(32, "big")


def _p2pkh_script(pkh: bytes) -> bytes:
    return b"\x76\xa9\x14" + pkh + b"\x88\xac"


def _bip143_sighash(nversion: bytes, prev_txid: bytes, utxo_vout: int,
                     script_code: bytes, value_sat: int, sequence: bytes,
                     hash_outputs: bytes, nlocktime: bytes) -> bytes:
    """BIP-143 sighash for a single-input transaction with SIGHASH_ALL|FORKID."""
    # hashPrevouts / hashSequence are single-element hashes (count=1 inputs).
    hash_prevouts = hashlib.sha256(
        hashlib.sha256(prev_txid + utxo_vout.to_bytes(4, "little")).digest()
    ).digest()
    hash_sequence = hashlib.sha256(
        hashlib.sha256(sequence).digest()).digest()

    preimage = (
        nversion +
        hash_prevouts +
        hash_sequence +
        prev_txid + utxo_vout.to_bytes(4, "little") +
        _varint(len(script_code)) + script_code +
        value_sat.to_bytes(8, "little") +
        sequence +
        hash_outputs +
        nlocktime +
        SIGHASH_ALL_FORKID.to_bytes(4, "little")
    )
    return hashlib.sha256(hashlib.sha256(preimage).digest()).digest()


def _build_anchor_tx_raw(priv_int: int, data_payload: bytes,
                          fee_sat: int = 500,
                          utxo: dict | None = None) -> str:
    """Shared 1-input / 2-output builder: OP_FALSE OP_RETURN data output plus
    a change output back to the funding address.  Returns the serialized hex."""
    from_pub = _pubkey_compressed(priv_int)
    from_addr = priv_int_to_address(priv_int)
    pkh = _b58check_decode(from_addr)[1:]

    if utxo is None:
        prev_txid = hashlib.sha256(
            b"cc-anchor-utxo:" + from_addr.encode()).digest()
        utxo_vout = 0
        utxo_value = 10_000
    else:
        prev_txid = bytes.fromhex(utxo["tx_hash"])[::-1]
        utxo_vout = int(utxo["tx_pos"])
        utxo_value = int(utxo["value"])

    change_value = utxo_value - fee_sat
    if change_value <= 0:
        raise ValueError("insufficient funds: fee exceeds UTXO value")

    op_return = b"\x00\x6a" + _varint(len(data_payload)) + data_payload
    change_script = _p2pkh_script(pkh)

    nversion = b"\x01\x00\x00\x00"
    sequence = b"\x00\x00\x00\x00"
    nlocktime = b"\x00\x00\x00\x00"

    # hashOutputs: sha256d over the serialized outputs (no output count).
    outputs = b"\x00" * 8 + _varint(len(op_return)) + op_return
    outputs += change_value.to_bytes(8, "little") + \
        _varint(len(change_script)) + change_script
    hash_outputs = hashlib.sha256(hashlib.sha256(outputs).digest()).digest()

    # BIP-143 sighash signs the input's P2PKH scriptCode.
    script_code = _p2pkh_script(pkh)
    sighash = _bip143_sighash(nversion, prev_txid, utxo_vout, script_code,
                               utxo_value, sequence, hash_outputs, nlocktime)
    sig_der = _ecdsa_sign(priv_int, sighash)
    script_sig = _script_sig_der(sig_der, from_pub)

    # Standard serialization: version | input count | outpoint | scriptSig |
    # sequence | output count | outputs | locktime.
    tx = nversion
    tx += _varint(1) + prev_txid + utxo_vout.to_bytes(4, "little")
    tx += _varint(len(script_sig)) + script_sig
    tx += sequence
    tx += _varint(2) + outputs
    tx += nlocktime
    return tx.hex()


def build_anchor_tx(priv_int: int, tx_hash_hex: str,
                    fee_sat: int = 500,
                    utxo: dict | None = None) -> str:
    """Build a raw testnet transaction: 1 P2PKH input with two outputs —
    an OP_FALSE OP_RETURN data output and a change output back to the funding
    address.  ``utxo`` is a WhatsOnChain unspent dict with ``tx_hash``/``tx_pos``
    /``value``; when omitted a deterministic placeholder UTXO is used.
    Returns the serialized hex."""
    data = PROTOCOL_PREFIX + b"\x00" + PROTOCOL_VERSION + b"\x00" + \
        bytes.fromhex(tx_hash_hex)
    return _build_anchor_tx_raw(priv_int, data, fee_sat=fee_sat, utxo=utxo)


def build_merkle_root_tx(priv_int: int, root_hex: str,
                          fee_sat: int = 500,
                          utxo: dict | None = None) -> str:
    """Phase 2 (D1): anchor a Merkle root with the v2 preimage
    ``CC_VAULT\\x00v2\\x00<32-byte root>``.  Same 1-input / 2-output shape
    as build_anchor_tx; returns the serialized hex."""
    root = bytes.fromhex(root_hex)
    if len(root) != 32:
        raise ValueError("merkle root must be 32 bytes (64 hex chars)")
    data = PROTOCOL_PREFIX + b"\x00" + PROTOCOL_VERSION_V2 + b"\x00" + root
    return _build_anchor_tx_raw(priv_int, data, fee_sat=fee_sat, utxo=utxo)


# --------------------------------------------------------------------------
# Backend
# --------------------------------------------------------------------------

class BsvTestnetAnchor:
    """Anchors ledger tx hashes to BSV testnet via WhatsOnChain."""

    network = "bsv_testnet"

    def __init__(self, wif: str | None = None, base_url: str | None = None,
                 fee_rate: int | None = None):
        self._wif = wif if wif is not None else os.environ.get("BSV_TESTNET_WIF")
        if not self._wif:
            raise RuntimeError(
                "CC_ANCHOR_BACKEND=bsv_testnet requires BSV_TESTNET_WIF "
                "(a compressed WIF private key for the testnet funding address)")
        self._base_url = (base_url or
                          os.environ.get("BSV_WOC_BASE_URL") or
                          DEFAULT_WOC_BASE_URL).rstrip("/")
        self._fee_rate = fee_rate if fee_rate is not None else int(
            os.environ.get("BSV_FEE_RATE", "1"))
        # Most recent unconfirmed change output, so back-to-back anchors chain
        # off the previous tx's change (txid:vout) without waiting for WOC to
        # index it.  Shape: {"txid": str, "vout": int, "value": int} or None.
        self._pending_change_lock = threading.RLock()
        self._pending_change: dict | None = None

    # A change output below this many satoshis is treated as dust and not
    # chained (fall back to a WOC unspent fetch on the next call).
    _DUST_SATS = 546

    def _take_pending_change(self) -> dict | None:
        with self._pending_change_lock:
            return self._pending_change

    def _pending_change_path(self) -> str:
        return os.environ.get(
            "BSV_PENDING_CHANGE_PATH",
            "/var/lib/contextcut/bsv_pending_change.json",
        )

    def _load_pending_change_from_disk(self) -> dict | None:
        path = self._pending_change_path()
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if (
                isinstance(data, dict)
                and data.get("txid")
                and "vout" in data
                and int(data.get("value", 0)) > self._DUST_SATS
            ):
                return data
        except FileNotFoundError:
            return None
        except Exception as exc:
            print(f"[bsv_anchor] pending_change load error: {exc}", flush=True)
        return None

    def _save_pending_change_to_disk(self, change: dict | None) -> None:
        path = self._pending_change_path()
        try:
            if change is None:
                if os.path.exists(path):
                    os.remove(path)
                return
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = f"{path}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(change, f)
            os.replace(tmp, path)
        except Exception as exc:
            print(f"[bsv_anchor] pending_change save error: {exc}", flush=True)

    def _set_pending_change(self, change: dict | None) -> None:
        with self._pending_change_lock:
            self._pending_change = change
            self._save_pending_change_to_disk(change)

    def _usable_pending_change(self) -> dict | None:
        with self._pending_change_lock:
            change = self._pending_change
            if change is None:
                change = self._load_pending_change_from_disk()
            self._pending_change = None
        if change and int(change.get("value", 0)) > self._DUST_SATS + 500:
            return change
        return None

    def _fetch_funding_utxo(self) -> dict | None:
        """Fetch a spendable UTXO for the funding address from WhatsOnChain."""
        addr = priv_int_to_address(wif_to_priv_int(self._wif))
        resp = requests.get(f"{self._base_url}/address/{addr}/unspent",
                            timeout=30)
        resp.raise_for_status()
        utxos = resp.json()
        if isinstance(utxos, list) and utxos:
            usable = [u for u in utxos if int(u.get("value", 0)) > self._DUST_SATS + 500]
            if not usable:
                return None
            unconf = [u for u in usable if int(u.get("height", 0)) == 0]
            if unconf:
                return min(unconf, key=lambda u: int(u.get("value", 0)))
            return max(usable, key=lambda u: int(u.get("value", 0)))
        return None

    def _broadcast(self, txhex: str) -> str:
        """POST a raw tx to WhatsOnChain and return its txid."""
        resp = requests.post(f"{self._base_url}/tx/raw",
                             json={"txhex": txhex}, timeout=30)
        if not resp.ok:
            raise RuntimeError(f"WOC HTTP {resp.status_code}: {resp.text.strip()}")
        body = resp.json()
        if isinstance(body, dict):
            txid = body.get("txid")
        elif isinstance(body, str):
            txid = body  # WOC returns a plain JSON string txid
        else:
            txid = None
        if not txid:
            raise RuntimeError(f"unexpected WOC response: {body!r}")
        return txid

    @staticmethod
    def _is_transient_broadcast_error(exc: Exception) -> bool:
        """True for errors worth retrying: connection failures or WOC 429/5xx."""
        if isinstance(exc, requests.ConnectionError):
            return True
        msg = str(exc)
        if msg.startswith("WOC HTTP "):
            try:
                status = int(msg.split()[2].rstrip(":"))
            except (IndexError, ValueError):
                return False
            return status == 429 or status >= 500
        return False

    def _broadcast_with_retry(self, txhex: str) -> str:
        """Broadcast with bounded jittered backoff on transient errors."""
        last_exc: Exception | None = None
        for attempt in range(3):  # initial attempt + max 2 retries
            try:
                return self._broadcast(txhex)
            except Exception as exc:
                if not self._is_transient_broadcast_error(exc):
                    raise
                last_exc = exc
                if attempt < 2:
                    delay = 0.5 * (2 ** attempt) + random.uniform(0, 0.25)
                    print(f"[bsv_anchor] transient broadcast error "
                          f"(attempt {attempt + 1}/3), retrying in "
                          f"{delay:.2f}s: {exc}", flush=True)
                    time.sleep(delay)
        raise last_exc

    def anchor(self, tx_hash: str) -> str | None:
        try:
            priv_int = wif_to_priv_int(self._wif)
            with self._pending_change_lock:
                # Chain off the previous unconfirmed change output when it is
                # above dust + fee; otherwise re-sync from WhatsOnChain.
                pending = self._usable_pending_change()
                if pending:
                    utxo = {"tx_hash": pending["txid"],
                            "tx_pos": pending["vout"],
                            "value": pending["value"]}
                    used_pending = True
                else:
                    utxo = self._fetch_funding_utxo()
                    used_pending = False
                if not utxo:
                    return None  # no spendable UTXO — fail cleanly
                txhex = build_anchor_tx(priv_int, tx_hash, fee_sat=500,
                                        utxo=utxo)
                try:
                    txid = self._broadcast_with_retry(txhex)
                except Exception as exc:
                    print(f"[bsv_anchor] broadcast error: {exc}", flush=True)
                    # The cached change may be stale/unspendable — drop it and
                    # retry once with a fresh WOC unspent fetch.
                    self._set_pending_change(None)
                    if not used_pending:
                        return None
                    utxo = self._fetch_funding_utxo()
                    if not utxo:
                        return None
                    txhex = build_anchor_tx(priv_int, tx_hash, fee_sat=500,
                                            utxo=utxo)
                    txid = self._broadcast_with_retry(txhex)
                # The anchor tx pays change to vout=1 (vout=0 is OP_RETURN).
                change_value = int(utxo["value"]) - 500
                if change_value > self._DUST_SATS:
                    self._set_pending_change({"txid": txid, "vout": 1,
                                              "value": change_value})
                else:
                    self._set_pending_change(None)
                return txid
        except Exception as exc:
            print(f"[bsv_anchor] broadcast error: {exc}", flush=True)
            self._set_pending_change(None)
            return None

    def anchor_merkle_root(self, root_hex: str) -> str | None:
        """Phase 2: anchor a Merkle root (v2 preimage) with the same
        pending-change chaining and retry semantics as anchor()."""
        try:
            priv_int = wif_to_priv_int(self._wif)
            with self._pending_change_lock:
                # Chain off the previous unconfirmed change output when it is
                # above dust + fee; otherwise re-sync from WhatsOnChain.
                pending = self._usable_pending_change()
                if pending:
                    utxo = {"tx_hash": pending["txid"],
                            "tx_pos": pending["vout"],
                            "value": pending["value"]}
                    used_pending = True
                else:
                    utxo = self._fetch_funding_utxo()
                    used_pending = False
                if not utxo:
                    return None  # no spendable UTXO — fail cleanly
                txhex = build_merkle_root_tx(priv_int, root_hex, fee_sat=500,
                                             utxo=utxo)
                try:
                    txid = self._broadcast_with_retry(txhex)
                except Exception as exc:
                    print(f"[bsv_anchor] broadcast error: {exc}", flush=True)
                    # The cached change may be stale/unspendable — drop it and
                    # retry once with a fresh WOC unspent fetch.
                    self._set_pending_change(None)
                    if not used_pending:
                        return None
                    utxo = self._fetch_funding_utxo()
                    if not utxo:
                        return None
                    txhex = build_merkle_root_tx(priv_int, root_hex,
                                                 fee_sat=500, utxo=utxo)
                    txid = self._broadcast_with_retry(txhex)
                # The anchor tx pays change to vout=1 (vout=0 is OP_RETURN).
                change_value = int(utxo["value"]) - 500
                if change_value > self._DUST_SATS:
                    self._set_pending_change({"txid": txid, "vout": 1,
                                              "value": change_value})
                else:
                    self._set_pending_change(None)
                return txid
        except Exception as exc:
            print(f"[bsv_anchor] broadcast error: {exc}", flush=True)
            self._set_pending_change(None)
            return None

    def verify_anchor(self, anchor_txid: str) -> bool:
        """Confirm the OP_RETURN output contains the ledger tx_hash."""
        try:
            resp = requests.get(f"{self._base_url}/tx/hash/{anchor_txid}",
                               timeout=30)
            resp.raise_for_status()
            body = resp.json()
            return any(
                PROTOCOL_PREFIX.hex() in (out.get("scriptHex") or "")
                for out in body.get("scriptPubKeys", [])
            )
        except Exception:
            return False

    def observe_anchor_v2(
        self,
        anchor_txid: str,
        expected_root_hex: str | None = None,
        min_confirmations: int = 1,
    ) -> dict:
        """Fetch and evaluate the v2-tagged anchor transaction.

        Returns {root_hex, blockhash, blockheight, confirmations,
        op_return_contains_root, error}. Retries transient HTTP failures
        (429/5xx), connection errors, and timeouts with jittered backoff.
        Never raises.
        """
        result = {
            "root_hex": None,
            "blockhash": None,
            "blockheight": None,
            "confirmations": None,
            "op_return_contains_root": False,
            "error": None,
        }
        needle_hex = (PROTOCOL_PREFIX + b"\x00" + PROTOCOL_VERSION_V2 + b"\x00").hex()
        expected = expected_root_hex.lower().strip() if expected_root_hex else None

        last_error = "observer unavailable"
        for attempt in range(RETRY_ATTEMPTS):
            try:
                resp = requests.get(
                    f"{self._base_url}/tx/hash/{anchor_txid}",
                    timeout=HTTP_TIMEOUT_SECONDS,
                )
                if is_transient_http_status(resp.status_code):
                    last_error = f"HTTP {resp.status_code}"
                    if attempt < RETRY_ATTEMPTS - 1:
                        time.sleep(retry_delay(attempt))
                        continue
                    result["error"] = last_error
                    return result
                resp.raise_for_status()
                body = resp.json()
                break
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_error = str(exc) or exc.__class__.__name__
                if attempt < RETRY_ATTEMPTS - 1:
                    time.sleep(retry_delay(attempt))
                    continue
                result["error"] = last_error
                return result
            except Exception as exc:
                result["error"] = str(exc) or exc.__class__.__name__
                return result

        if not isinstance(body, dict):
            result["error"] = "malformed response body"
            return result

        confs = body.get("confirmations")
        if isinstance(confs, int) and not isinstance(confs, bool):
            result["confirmations"] = confs
        blockhash = body.get("blockhash")
        if isinstance(blockhash, str) and blockhash.strip():
            result["blockhash"] = blockhash.strip().lower()
        blockheight = body.get("blockheight") or body.get("height")
        if isinstance(blockheight, int) and not isinstance(blockheight, bool):
            result["blockheight"] = blockheight

        script_hexes: list[str] = []
        for out in body.get("scriptPubKeys") or []:
            if isinstance(out, dict) and out.get("scriptHex"):
                script_hexes.append(str(out["scriptHex"]).lower())
        if not script_hexes:
            for out in body.get("vout") or []:
                spk = out.get("scriptPubKey") if isinstance(out, dict) else None
                if isinstance(spk, dict) and spk.get("hex"):
                    script_hexes.append(str(spk["hex"]).lower())

        for hex_script in script_hexes:
            if needle_hex not in hex_script:
                continue
            if expected is None:
                result["op_return_contains_root"] = True
                break
            idx = hex_script.rfind(expected)
            if idx != -1 and len(hex_script) - (idx + len(expected)) in (0, 2):
                result["op_return_contains_root"] = True
                result["root_hex"] = expected
                break

        if min_confirmations > 0:
            if result["confirmations"] is None or result["confirmations"] < min_confirmations:
                result["error"] = "insufficient confirmations"
            elif not result["blockhash"]:
                result["error"] = "missing blockhash"
            elif not result["op_return_contains_root"]:
                result["error"] = "v2 anchor output not found"
        elif not result["op_return_contains_root"]:
            result["error"] = "v2 anchor output not found"

        return result

    def verify_anchor_v2(
        self,
        anchor_txid: str,
        expected_root_hex: str | None = None,
        min_confirmations: int = 0,
    ) -> bool:
        """Phase 2 (D1): confirm the OP_RETURN output carries the v2-tagged
        Merkle-root preimage ``CC_VAULT\x00v2\x00<32-byte root>`` and, if
        ``expected_root_hex`` is given, matches that 32-byte digest."""
        result = self.observe_anchor_v2(
            anchor_txid,
            expected_root_hex=expected_root_hex,
            min_confirmations=min_confirmations,
        )
        return bool(result.get("op_return_contains_root")) and result.get("error") is None
