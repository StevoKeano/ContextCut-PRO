#!/usr/bin/env python3
"""threshold_committee_poc.py — standalone 2-of-3 Shamir's Secret Sharing POC."""

import hashlib
import json
import os
import sys

P = (1 << 521) - 1
THRESHOLD = 2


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


def _case_single_share_fails(key: bytes, shares: list) -> bool:
    try:
        recovered = _quorum_reconstruct(shares[:1])
        return recovered == _int_to_key(_key_to_int(key))
    except ValueError:
        return True


def _case_any_two_shares_succeed(key: bytes, shares: list) -> bool:
    expected = _key_to_int(key)
    for i, j in ((0, 1), (0, 2), (1, 2)):
        recovered = _quorum_reconstruct([shares[i], shares[j]])
        if (int.from_bytes(recovered, "big") % P) != expected:
            return False
    return True


def _case_stale_epoch_node_refuses(key: bytes, shares: list) -> bool:
    new_epoch = shares[0]["epoch"] + 1
    secret_int = _key_to_int(key)
    mixed = [
        _make_share(secret_int, shares[0]["x"], shares[0]["pubkey"], new_epoch),
        shares[2],
    ]
    try:
        _quorum_reconstruct(mixed)
        return False
    except ValueError:
        return True


def _case_colliding_recipient_denied(key: bytes, shares: list) -> bool:
    other_pubkey = hashlib.sha256(b"other-party").digest()
    colliding = [
        shares[0],
        _make_share(_key_to_int(key), shares[1]["x"], other_pubkey, shares[1]["epoch"]),
    ]
    try:
        _quorum_reconstruct(colliding)
        return False
    except ValueError:
        return True


def _run_self_test() -> int:
    key = os.urandom(32)
    pubkey = hashlib.sha256(b"committee-party").digest()
    epoch = 1
    secret_int = _key_to_int(key)
    a1 = int.from_bytes(os.urandom(64), "big") % P
    shares = [_make_share(secret_int, x, pubkey, epoch, a1) for x in range(1, 4)]

    results = {
        "single_share_fails": _case_single_share_fails(key, shares),
        "any_two_shares_succeed": _case_any_two_shares_succeed(key, shares),
        "stale_epoch_node_refuses": _case_stale_epoch_node_refuses(key, shares),
        "colliding_recipient_denied": _case_colliding_recipient_denied(key, shares),
    }
    all_passed = all(results.values())
    print(json.dumps({"cases": results, "all_passed": all_passed}, separators=(",", ":")))
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(_run_self_test())
