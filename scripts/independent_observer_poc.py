#!/usr/bin/env python3
"""independent_observer_poc.py — standalone dual-observer consensus POC.

Stdlib only. No HTTP servers, no sockets, no writes outside the repo.

Defines a pure evaluate_observers() function and runs a 4-case in-process
self-test, printing a compact single-line JSON result. Exit 0 only if all
cases pass.
"""

import json
import sys


def evaluate_observers(obs_a, obs_b, min_confirmations=1):
    """Pure consensus evaluation over two independent observer results.

    Returns {"state": ..., "status": ..., "allow_access": ...}.
    """
    if obs_a is None or obs_b is None:
        return {"state": "observer_unavailable", "status": "STATE_UNCERTAIN",
                "allow_access": False}
    if obs_a.get("error") or obs_b.get("error"):
        return {"state": "observer_unavailable", "status": "STATE_UNCERTAIN",
                "allow_access": False}

    root_a = obs_a.get("root_hex")
    root_b = obs_b.get("root_hex")
    hash_a = obs_a.get("blockhash")
    hash_b = obs_b.get("blockhash")
    if root_a != root_b or hash_a != hash_b:
        return {"state": "disagreement", "status": "STATE_UNCERTAIN",
                "allow_access": False}

    conf_a = obs_a.get("confirmations")
    conf_b = obs_b.get("confirmations")
    if not isinstance(conf_a, int) or not isinstance(conf_b, int) \
            or conf_a < min_confirmations or conf_b < min_confirmations:
        return {"state": "mempool_only", "status": "STATE_UNCERTAIN",
                "allow_access": False}

    return {"state": "confirmed_chain", "status": "ALLOW",
            "allow_access": True}


def _observer(root_hex="ab" * 32, blockhash="cd" * 32, confirmations=3):
    return {"root_hex": root_hex, "blockhash": blockhash,
            "confirmations": confirmations, "error": None}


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

    all_passed = all(c["passed"] for c in cases)
    print(json.dumps({"cases": cases, "all_passed": all_passed},
                     separators=(",", ":")))
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(_run_self_test())