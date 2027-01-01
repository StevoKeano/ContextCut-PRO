> **Tagline:** Server-side cryptographic custody anchored on the BSV blockchain—with epoch-gated revocation, timed-loan expiry, and Ed25519 return-only handoffs.

# ContextCut-PRO Vault Evidence Register

Reviewed: 2026-12-31 | Environment: `openclaw` (`127.0.0.1:8790` live service kept untouched; PoCs run in `TemporaryDirectory` with isolated `CC_EPOCH_STORE_PATH`) | Independent audit: none claimed.

| ID | Layer | Artifact / Proof | Observed Result | Hard Limitation |
| :--- | :--- | :--- | :--- | :--- |
| `CC-E01` | Layer 1: Testnet & Revocation | `scripts/epoch_revocation_poc.py` + `verify_anchor_v2` | 6/6 epoch/revocation steps pass; `txid` `f6a534ae9e2959cb0f511726305722cf8cb2303bcb917677555b10923a479aef` matches root `e1c56320f0cc487e882169a46c2147aa7d9abaa384557b74c110976ab3348270` (`min_confirmations=1`). | Single-provider read check in PoC; no multi-device testnet custody/return run or dual-provider header/BEEF revalidation yet. |
| `CC-E02` | Layer 2: Freeze & Race Ordering | `scripts/freeze_race_poc.py` | Both `freeze_first` (`403 DEVICE_RETIRED`) and `receipt_first` (prior `200` + `MINT` receipt retained, post-retire `403 DEVICE_RETIRED`) pass, exit `0`. | Software/API ordering harness only; not a distributed consensus or hardware-enforced atomic race proof. |
| `CC-E03` | Layer 3: Loan & Epoch Lifecycle | `scripts/epoch_lifecycle_poc.py` | All 6 UTC-stamped phases pass (`ISSUED`, `RENEWED`, `BUMPED_403`, `REISSUED`, `RETIRED_403`, `CLOSED` for session `fdbd78cfe5d846bc916182e6fc09822f`), exit `0`. | Uses `CC_ANCHOR_BACKEND=noop` and isolated temp DBs; no timed-loan expiry scheduler or multi-party custody transfer yet. |
| `CC-E04` | Layer 4: Client & OS Surface | Browser `tile_viewer.html` + `tile_gate.py` | Server-gated tile delivery, `200`/`403` enforcement, and Ed25519 owner pubkey display verified; legacy tokens remain backward-compatible for `seller.pdf`. | No Android/iOS client, no OS screenshot/copy/export blocking, no secure-element attestation, and no plaintext-after-disclosure erasure. |

## Not Yet Established
- Physical-phone or hardware-attested protected rendering and OS capture/clipboard refusal.
- End-to-end public-testnet multi-party loan expiry, autonomous return, and dual-provider header/BEEF revalidation.
- Production SLA/availability guarantees, independent key custody, or external cryptographic audit.

### Track 1–3 Server-Side Parity Additions (`CC-E05`–`CC-E07`)

| ID | Control / Claim | Artifact | Result (UTC) | Honest Caveat / Scope Limit |
| :--- | :--- | :--- | :--- | :--- |
| `CC-E05` | Dual-path `bsv_testnet` anchor verification | `scripts/dual_provider_verify_poc.py` | **PASS** — `agreement: true`, `all_passed: true` on batch 1 txid `f6a534ae9e2959cb0f511726305722cf8cb2303bcb917677555b10923a479aef` (`140` confirmations, block `1778007`, blockhash `00000000c3f0714d25d64ee37efbaf2a13d07ac4bbf8732e04d7d8adb2bcf06a`, root `e1c56320f0cc487e882169a46c2147aa7d9abaa384557b74c110976ab3348270`) | Both paths currently query **WhatsOnChain** (`GET /v1/bsv/test/tx/hash/{txid}` JSON + `GET /v1/bsv/test/tx/{txid}/hex` raw hex with case-insensitive root fallback). Proves parser/root consistency without `BSV_TESTNET_WIF`, not two independent upstream indexers. |
| `CC-E06` | Real-clock timed-loan expiry & auto-return | `scripts/timed_loan_expiry_poc.py` | **PASS** — `2027-01-01T06:50:27Z`–`06:50:32Z` (`ttl_seconds=2`): `pre_expiry_allowed: true`, `post_expiry_denied: true`, `lease_issued_and_served: true`, `lease_expired_recorded: true`, `lease_expired_deduped: true`, `forged_expired_ignored: true`, `auto_return_implemented: false`, `audit_events: ["LEASE_ISSUED", "TILE_SERVED", "LEASE_EXPIRED"]`, `all_passed: true` (`exit=0`) | Isolated `TemporaryDirectory` run (zero writes to `/var/lib/contextcut/`). `LEASE_EXPIRED` is emitted lazily on signature-verified post-expiry rejection (deduped per `sid`); no `AUTO_RETURNED` table/transition exists yet (`auto_return_implemented: false`). Patch verified in `TemporaryDirectory` — not yet deployed to `~/contextcut/` or restarted into `tile-gate.service`. |
| `CC-E07` | Multi-party custody transfer & return-only revalidation | `scripts/multi_party_custody_poc.py` | **PASS** — Party A (`73eac7613868972b`) → Party B (`e3ef0575eaed51e4`) → Party A: `mint_party_a`, `transfer_a_to_b`, `party_b_active_custody`, `party_a_denied_active_custody` (`403`), `return_b_to_a`, `party_a_custody_restored`, `party_b_denied_after_return`, `return_only_revalidation` (`A: OK`, `B: DEVICE_RETIRED`), and `custody_chain_valid` (`MINT → TRANSFER → TRANSFER`) all `true` | Isolated `TemporaryDirectory` store with `CC_ANCHOR_BACKEND=noop`; does not broadcast new on-chain transactions or prove live multi-device custody. |

### Server-Side Gap-Closure PoCs (`CC-E08`–`CC-E10`)

| ID | Control / Claim | Artifact | Result (UTC) | Honest Caveat / Scope Limit |
| :--- | :--- | :--- | :--- | :--- |
| `CC-E08` | Adversarial refusal (replay, rollback, transfer, retirement) | `scripts/adversarial_refusal_poc.py` | **PASS** — `2027-01-01` (`exit=0`): `replay_denied` (`401 lease revoked`), `rollback_denied` (`403 DEVICE_RETIRED`), `pending_transfer_hold` (`403 ownership frozen or transferred`), `retained_ciphertext_unusable` (`403 DEVICE_RETIRED`), `missing_symbols: []`, `custody_chain_valid: true`, `all_passed: true` | Isolated `TemporaryDirectory` store with zero writes to `/var/lib/contextcut/`; does not execute live multi-device attacks or broadcast on-chain transactions. |
| `CC-E09` | Independent-observer `STATE_UNCERTAIN` gating | `scripts/independent_observer_poc.py` | **PASS** — `2027-01-01` (`exit=0`): pure `evaluate_observers()` 4/4 cases (`confirmed_chain`→`ALLOW`, `disagreement`/`mempool_only`/`observer_unavailable`→`STATE_UNCERTAIN`) | In-process stdlib decision-logic self-test (no HTTP servers or live second BSV testnet indexer beyond WhatsOnChain). |
| `CC-E10` | 2-of-3 Shamir threshold committee with `(pubkey, epoch)` binding | `scripts/threshold_committee_poc.py` | **PASS** — `2027-01-01` (`exit=0`): `{"cases":{"single_share_fails":true,"any_two_shares_succeed":true,"stale_epoch_node_refuses":true,"colliding_recipient_denied":true},"all_passed":true}` | In-process 3-node stdlib simulation over $GF(2^{521}-1)$ with shared random slope `a1`; no networked committee nodes, HSM/MPC transport, or persistent share rotation. |

*(Note: `scripts/demo_evidence_60s.sh` is added alongside these PoCs as a 5-step read-only runner for `CC-E01`–`CC-E07`.)*

#### Still Not Yet Established
- **Two independent BSV testnet indexers / header-BEEF SPV proofs** (beyond WhatsOnChain JSON + raw hex).
- **Native mobile client & OS capture protections** (Android/iOS render journals, screenshot/copy blocking, hardware attestation).
- **Live multi-party public-testnet loan/return flows** (current `CC-E06` and `CC-E07` runs use isolated `TemporaryDirectory` ledgers and `noop` anchoring).
- **Distributed multi-host threshold committee & key-ceremony ops** (current `CC-E10` PoC is an in-process 3-node stdlib simulation without network transport, HSM-backed shares, or automated share rotation/persistence).

> **Scope Boundary:** ContextCut-PRO Vault establishes server-side cryptographic custody, epoch gating, timed-loan expiry, `bsv_testnet` anchor-verification parity, adversarial refusal checks, observer `STATE_UNCERTAIN` gating, and in-process 2-of-3 threshold-committee simulation (`CC-E01`–`CC-E10`) without claiming native Android/iOS clients, OS-level screenshot/capture blocking, or Play Integrity / App Attest hardware attestation.
