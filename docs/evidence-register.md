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
