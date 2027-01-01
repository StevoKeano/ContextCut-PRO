#!/usr/bin/env python3
"""threshold_committee_harness.py — Step 5A harness: mTLS committee servers,
AAD-sealed share store, GF(2**521-1) 2-of-3 Shamir, E+1 staging/cutover cases."""

import hashlib
import base64
import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ssl import SSLContext, PROTOCOL_TLS_CLIENT, CERT_NONE, CERT_REQUIRED

P = (1 << 521) - 1
THRESHOLD = 2
NODE_IDS = ("node-1", "node-2", "node-3")
PARTY_ID = "committee-party"
EPOCH = 1

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    _HAVE_CRYPTO = True
except ImportError:
    _HAVE_CRYPTO = False


def _openssl_available() -> bool:
    try:
        subprocess.run(["openssl", "version"], capture_output=True, timeout=10, check=True)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _fail_closed(reason: str) -> int:
    print(json.dumps({"error": reason, "cases": {}, "all_passed": False}, separators=(",", ":")))
    return 1


# ---------------------------------------------------------------- Shamir (GF(2**521-1))

def _key_to_int(key: bytes) -> int:
    return int.from_bytes(key, "big")


def _int_to_key(value: int) -> bytes:
    return (value % P).to_bytes(66, "big")


def _share_binding(pubkey: bytes, epoch: int) -> bytes:
    return hashlib.sha256(pubkey + epoch.to_bytes(8, "big")).digest()


def _make_share(secret_int: int, x: int, pubkey: bytes, epoch: int, a1=None) -> dict:
    if a1 is None:
        a1 = int.from_bytes(os.urandom(64), "big") % P
    y = (secret_int + a1 * x) % P
    return {
        "x": x,
        "y": y,
        "pubkey": pubkey,
        "epoch": epoch,
        "binding": _share_binding(pubkey, epoch),
    }


def _lagrange_at_zero(shares: list) -> int:
    secret = 0
    for i, si in enumerate(shares):
        num = 1
        den = 1
        for j, sj in enumerate(shares):
            if i == j:
                continue
            num = num * (-sj["x"]) % P
            den = den * (si["x"] - sj["x"]) % P
        secret = (secret + si["y"] * num * pow(den, P - 2, P)) % P
    return secret


def _quorum_reconstruct(shares: list) -> bytes:
    if len(shares) < THRESHOLD:
        raise ValueError("insufficient quorum")
    bindings = {s["binding"] for s in shares}
    if len(bindings) != 1:
        raise ValueError("binding mismatch: shares not bound to same (pubkey, epoch)")
    return _int_to_key(_lagrange_at_zero(shares))


# ---------------------------------------------------------------- AAD-sealed share store

def _share_aad(node_id: str, epoch: int, party_id: str) -> bytes:
    return f"{node_id}|{epoch}|{party_id}|gf521".encode()


def _encode_share_obj(obj):
    if isinstance(obj, bytes):
        return {"__bytes_b64__": base64.b64encode(obj).decode("ascii")}
    raise TypeError(f"Object of type {obj.__class__.__name__} is not JSON serializable")


def _decode_share_obj(obj):
    if "__bytes_b64__" in obj and len(obj) == 1:
        return base64.b64decode(obj["__bytes_b64__"].encode("ascii"))
    return obj


def seal_share(share: dict, node_id: str, epoch: int, key: bytes) -> bytes:
    aes = AESGCM(key)
    nonce = os.urandom(12)
    plaintext = json.dumps(share, separators=(",", ":"), default=_encode_share_obj).encode()
    return nonce + aes.encrypt(nonce, plaintext, _share_aad(node_id, epoch, PARTY_ID))


def unseal_share(blob: bytes, node_id: str, epoch: int, key: bytes) -> dict:
    aes = AESGCM(key)
    nonce, ciphertext = blob[:12], blob[12:]
    raw = aes.decrypt(nonce, ciphertext, _share_aad(node_id, epoch, PARTY_ID)).decode()
    return json.loads(raw, object_hook=_decode_share_obj)


def tamper_sealed_share(blob: bytes) -> bytes:
    out = bytearray(blob)
    out[12] ^= 0x01
    return bytes(out)


# ---------------------------------------------------------------- ephemeral PKI via openssl

def _run(cmd: list, cwd: str) -> None:
    subprocess.run(cmd, cwd=cwd, capture_output=True, check=True, timeout=60)


def build_pki(root: str) -> dict:
    os.makedirs(root, exist_ok=True)

    def openssl(*args):
        _run(["openssl", *args], cwd=root)

    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key",
            "-out", "ca.crt", "-days", "365", "-subj", "/CN=harness-ca")
    for name in (*NODE_IDS, "client-valid", "client-untrusted"):
        openssl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{name}.key",
                "-out", f"{name}.csr", "-subj", f"/CN={name}")
        openssl("x509", "-req", "-in", f"{name}.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
                "-CAcreateserial", "-days", "365", "-out", f"{name}.crt")
    openssl("pkcs12", "-export", "-passout", "pass:harness",             "-inkey", "client-valid.key", "-in", "client-valid.crt", "-certfile", "ca.crt",
            "-out", "client-valid.p12")
    return {
        "ca": os.path.join(root, "ca.crt"),
        "node_crt": {n: os.path.join(root, f"{n}.crt") for n in NODE_IDS},
        "node_key": {n: os.path.join(root, f"{n}.key") for n in NODE_IDS},
        "client_crt": os.path.join(root, "client-valid.crt"),
        "client_key": os.path.join(root, "client-valid.key"),
        "client_untrusted_crt": os.path.join(root, "client-untrusted.crt"),
        "client_untrusted_key": os.path.join(root, "client-untrusted.key"),
    }


def _ephemeral_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------- mTLS committee server

class _CommitteeState:
    def __init__(self):
        self.lock = threading.Lock()
        self.shares: dict = {}
        self.epoch = EPOCH
        self.staged_epoch = None
        self.staged_shares: dict = {}
        self.nonce_cache: set = set()
        self.retired_epochs: set = set()

    def attest(self, epoch: int, nonce: str, recipient_pubkey: bytes, share: dict) -> dict:
        with self.lock:
            if epoch in self.retired_epochs or epoch < self.epoch:
                return {"status": "EPOCH_STALE", "epoch": epoch}
            if epoch != self.epoch:
                return {"status": "EPOCH_STALE", "epoch": epoch}
            if nonce in self.nonce_cache:
                return {"status": "NONCE_REPLAY", "nonce": nonce}
            if share["binding"] != _share_binding(recipient_pubkey, epoch):
                return {"status": "RECIPIENT_DENIED", "reason": "pubkey binding mismatch"}
            self.nonce_cache.add(nonce)
            partial = hashlib.sha256(
                share["binding"] + share["y"].to_bytes(66, "big")
            ).hexdigest()
            return {"status": "OK", "epoch": epoch, "partial_proof": partial}


def _make_server(state: _CommitteeState, pki: dict, node_id: str) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code: int, payload: dict):
            body = json.dumps(payload, separators=(",", ":")).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                self._send(200, {"status": "ok", "node": node_id, "epoch": state.epoch})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/attest":
                self._send(404, {"error": "not found"})
                return
            length = int(self.headers.get("Content-Length", 0))
            try:
                req = json.loads(self.rfile.read(length).decode(), object_hook=_decode_share_obj)
                result = state.attest(
                    int(req["epoch"]),
                    str(req["nonce"]),
                    bytes.fromhex(req["recipient_pubkey"]),
                    req["share"],
                )
                self._send(200, result)
            except (KeyError, ValueError):
                self._send(400, {"error": "bad request"})

    server = ThreadingHTTPServer(("127.0.0.1", _ephemeral_port()), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(pki["node_crt"][node_id], pki["node_key"][node_id])
    ctx.load_verify_locations(pki["ca"])
    ctx.verify_mode = CERT_REQUIRED
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    return server


def _serve(server: ThreadingHTTPServer) -> threading.Thread:
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return t


def _attest(url: str, pki: dict, payload: dict) -> dict:
    import urllib.request
    ctx = SSLContext(PROTOCOL_TLS_CLIENT)
    ctx.load_cert_chain(pki["client_crt"], pki["client_key"])
    ctx.load_verify_locations(pki["ca"])
    ctx.check_hostname = False
    ctx.verify_mode = CERT_REQUIRED
    req = urllib.request.Request(
        url, data=json.dumps(payload, separators=(",", ":"), default=_encode_share_obj).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, context=ctx, timeout=10) as resp:
        return json.loads(resp.read().decode())


# ---------------------------------------------------------------- harness cases

def _case_quorum_2_of_3(state: _CommitteeState, pki: dict) -> bool:
    key = os.urandom(32)
    pubkey = hashlib.sha256(PARTY_ID.encode()).digest()
    a1 = int.from_bytes(os.urandom(64), "big") % P
    shares = [_make_share(_key_to_int(key), x, pubkey, EPOCH, a1) for x in range(1, 4)]
    store_key = hashlib.sha256(b"store-key").digest()
    for node_id, share in zip(NODE_IDS, shares):
        state.shares[node_id] = seal_share(share, node_id, EPOCH, store_key)
    servers = []
    try:
        for node_id in NODE_IDS:
            server = _make_server(state, pki, node_id)
            servers.append(server)
            _serve(server)
            time.sleep(0.05)
        url = f"https://127.0.0.1:{servers[0].server_address[1]}/attest"
        nonce = secrets.token_hex(16)
        results = [
            _attest(url, pki, {
                "epoch": EPOCH,
                "nonce": nonce + str(i),
                "recipient_pubkey": pubkey.hex(),
                "share": shares[i],
            })
            for i in range(THRESHOLD)
        ]
        if not all(r["status"] == "OK" and "partial_proof" in r for r in results):
            return False
        recovered = _quorum_reconstruct(shares[:THRESHOLD])
        return recovered == _int_to_key(_key_to_int(key))
    finally:
        for server in servers:
            server.shutdown()


def _case_sub_threshold_fails_closed(state: _CommitteeState, pki: dict) -> bool:
    key = os.urandom(32)
    pubkey = hashlib.sha256(PARTY_ID.encode()).digest()
    a1 = int.from_bytes(os.urandom(64), "big") % P
    shares = [_make_share(_key_to_int(key), x, pubkey, EPOCH, a1) for x in range(1, 4)]
    try:
        _quorum_reconstruct(shares[:1])
        return False
    except ValueError:
        return True


def _case_stale_epoch_refused(state: _CommitteeState, pki: dict) -> bool:
    pubkey = hashlib.sha256(PARTY_ID.encode()).digest()
    a1 = int.from_bytes(os.urandom(64), "big") % P
    stale_share = _make_share(_key_to_int(os.urandom(32)), 1, pubkey, EPOCH - 1, a1)
    server = _make_server(state, pki, NODE_IDS[0])
    try:
        _serve(server)
        time.sleep(0.05)
        url = f"https://127.0.0.1:{server.server_address[1]}/attest"
        result = _attest(url, pki, {
            "epoch": EPOCH - 1,
            "nonce": secrets.token_hex(16),
            "recipient_pubkey": pubkey.hex(),
            "share": stale_share,
        })
        return result["status"] == "EPOCH_STALE"
    finally:
        server.shutdown()


def _case_recipient_collision_denied(state: _CommitteeState, pki: dict) -> bool:
    key = os.urandom(32)
    pubkey = hashlib.sha256(PARTY_ID.encode()).digest()
    other_pubkey = hashlib.sha256(b"other-party").digest()
    a1 = int.from_bytes(os.urandom(64), "big") % P
    shares = [
        _make_share(_key_to_int(key), 1, pubkey, EPOCH, a1),
        _make_share(_key_to_int(key), 2, other_pubkey, EPOCH, a1),
    ]
    try:
        _quorum_reconstruct(shares)
        return False
    except ValueError:
        pass
    server = _make_server(state, pki, NODE_IDS[0])
    try:
        _serve(server)
        time.sleep(0.05)
        url = f"https://127.0.0.1:{server.server_address[1]}/attest"
        result = _attest(url, pki, {
            "epoch": EPOCH,
            "nonce": secrets.token_hex(16),
            "recipient_pubkey": other_pubkey.hex(),
            "share": shares[0],
        })
        return result["status"] == "RECIPIENT_DENIED"
    finally:
        server.shutdown()


# ---------------------------------------------------------------- E+1 staging / dual-read / cutover (5B)

def _stage_epoch(state: _CommitteeState, epoch: int, shares: list) -> None:
    with state.lock:
        state.staged_epoch = epoch
        state.staged_shares = {n: s for n, s in zip(NODE_IDS, shares)}


def _dual_read(state: _CommitteeState, node_id: str, store_key: bytes) -> list:
    with state.lock:
        active = state.shares.get(node_id)
        staged = None
        if state.staged_epoch is not None:
            staged = state.staged_shares.get(node_id)
    out = []
    if active is not None:
        out.append(unseal_share(active, node_id, state.epoch, store_key))
    if staged is not None:
        out.append(unseal_share(staged, node_id, state.staged_epoch, store_key))
    return out


def _cutover(state: _CommitteeState) -> None:
    with state.lock:
        if state.staged_epoch is None:
            return
        state.retired_epochs.add(state.epoch)
        state.epoch = state.staged_epoch
        state.shares = dict(state.staged_shares)
        state.staged_epoch = None
        state.staged_shares = {}


def _retire_stale(state: _CommitteeState) -> None:
    with state.lock:
        state.retired_epochs.add(state.epoch - 1)


def _case_e_plus_1_staging(state: _CommitteeState, pki: dict) -> bool:
    next_epoch = state.epoch + 1
    key = os.urandom(32)
    pubkey = hashlib.sha256(PARTY_ID.encode()).digest()
    a1 = int.from_bytes(os.urandom(64), "big") % P
    shares = [_make_share(_key_to_int(key), x, pubkey, next_epoch, a1) for x in range(1, 4)]
    store_key = hashlib.sha256(b"store-key").digest()
    with state.lock:
        state.staged_epoch = next_epoch
        state.staged_shares = {
            node_id: seal_share(share, node_id, next_epoch, store_key)
            for node_id, share in zip(NODE_IDS, shares)
        }
    servers = []
    try:
        for node_id in NODE_IDS:
            server = _make_server(state, pki, node_id)
            servers.append(server)
            _serve(server)
            time.sleep(0.05)
        url = f"https://127.0.0.1:{servers[0].server_address[1]}/attest"
        nonce = secrets.token_hex(16)
        staged_resp = _attest(url, pki, {
            "epoch": next_epoch,
            "nonce": nonce + "-staged",
            "recipient_pubkey": pubkey.hex(),
            "share": shares[0],
        })
        return (
            state.staged_epoch == next_epoch
            and len(state.staged_shares) == len(NODE_IDS)
            and staged_resp.get("status") == "EPOCH_STALE"
        )
    finally:
        for server in servers:
            server.shutdown()


def _case_dual_read(state: _CommitteeState, pki: dict) -> bool:
    if state.staged_epoch is None or not state.staged_shares:
        return False
    store_key = hashlib.sha256(b"store-key").digest()
    try:
        active_unsealed = {
            node_id: unseal_share(blob, node_id, state.epoch, store_key)
            for node_id, blob in state.shares.items()
        }
        staged_unsealed = {
            node_id: unseal_share(blob, node_id, state.staged_epoch, store_key)
            for node_id, blob in state.staged_shares.items()
        }
    except Exception:
        return False
    return set(active_unsealed.keys()) == set(NODE_IDS) and set(staged_unsealed.keys()) == set(NODE_IDS)


def _case_cutover(state: _CommitteeState, pki: dict) -> bool:
    if state.staged_epoch is None or not state.staged_shares:
        return False
    old_epoch = state.epoch
    new_epoch = state.staged_epoch
    with state.lock:
        state.retired_epochs.add(old_epoch)
        state.epoch = new_epoch
        state.shares = dict(state.staged_shares)
        state.staged_epoch = None
        state.staged_shares = {}
    key = os.urandom(32)
    pubkey = hashlib.sha256(PARTY_ID.encode()).digest()
    a1 = int.from_bytes(os.urandom(64), "big") % P
    shares = [_make_share(_key_to_int(key), x, pubkey, new_epoch, a1) for x in range(1, 4)]
    servers = []
    try:
        for node_id in NODE_IDS:
            server = _make_server(state, pki, node_id)
            servers.append(server)
            _serve(server)
            time.sleep(0.05)
        url = f"https://127.0.0.1:{servers[0].server_address[1]}/attest"
        nonce = secrets.token_hex(16)
        stale_resp = _attest(url, pki, {
            "epoch": old_epoch,
            "nonce": nonce + "-old",
            "recipient_pubkey": pubkey.hex(),
            "share": shares[0],
        })
        new_results = [
            _attest(url, pki, {
                "epoch": new_epoch,
                "nonce": f"{nonce}-new-{i}",
                "recipient_pubkey": pubkey.hex(),
                "share": shares[i],
            })
            for i in range(THRESHOLD)
        ]
        recovered = _quorum_reconstruct(shares[:THRESHOLD])
        return (
            stale_resp.get("status") == "EPOCH_STALE"
            and all(r.get("status") == "OK" and "partial_proof" in r for r in new_results)
            and recovered == _int_to_key(_key_to_int(key))
        )
    finally:
        for server in servers:
            server.shutdown()


# ---------------------------------------------------------------- main

def main() -> int:
    if not _HAVE_CRYPTO:
        return _fail_closed("cryptography AESGCM unavailable")
    if not _openssl_available():
        return _fail_closed("openssl CLI unavailable")

    state = _CommitteeState()
    try:
        with tempfile.TemporaryDirectory(prefix="tch-") as tmp:
            pki = build_pki(tmp)
            cases = {
                "quorum_2_of_3": _case_quorum_2_of_3(state, pki),
                "sub_threshold_fails_closed": _case_sub_threshold_fails_closed(state, pki),
                "stale_epoch_refused": _case_stale_epoch_refused(state, pki),
                "recipient_collision_denied": _case_recipient_collision_denied(state, pki),
                "e_plus_1_staging": _case_e_plus_1_staging(state, pki),
                "dual_read": _case_dual_read(state, pki),
                "cutover": _case_cutover(state, pki),
            }
    except subprocess.CalledProcessError as exc:
        return _fail_closed(f"PKI generation failed: {exc}")
    except OSError as exc:
        return _fail_closed(f"harness environment error: {exc}")

    all_passed = all(cases.values())
    print(json.dumps({"cases": cases, "all_passed": all_passed}, separators=(",", ":")))
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())