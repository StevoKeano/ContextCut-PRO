# ContextCut-PRO Vault — Operational Evidence (2026-12-29 / 2026-12-30 UTC)

- Service: tile-gate.service (127.0.0.1:8790, cwd /home/steve/contextcut, PID 378731 after restart)
- Parity: ownership_ledger.py, tile_gate.py, bsv_anchor.py matched (zero diff -u)
- Live smoke tests:
  - id=18 MINT (smoke-mint-only-1798603183.pdf): ANCHORED, 6ab92d5383809e1c3b1f53139126becd8e93b9b9e5770cee4cdebf207a579870
  - id=19 MINT + id=20 TRANSFER (smoke-chain-*): both ANCHORED (fb41cf8e...42b0ed74, 71c1c061...a9fe0b01), chain_valid=true
- Hardening: bsv_anchor.py outer except now calls _set_pending_change(None); added bounded retry/backoff for transient errors; pytest tests/test_bsv_anchor.py passed (12/12)
- Filtered prod ledger health (excluding smoke-chain-%, smoke-mint-only-%, seller-test%, ledger-test-%):
  ANCHORED | tx_count=4 | error_count=0 | latest_ts_utc=2026-12-30T02:19:39.027591+00:00
